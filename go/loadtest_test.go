package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
)

func TestSetLocalRequestHeadersAddsConfiguredDemoCredentialsAndOrigin(t *testing.T) {
	t.Setenv("DEMO_USERNAME", "reviewer")
	t.Setenv("DEMO_PASSWORD", "long-test-password")
	t.Setenv("RENDER_EXTERNAL_HOSTNAME", "demo.onrender.com")
	t.Setenv("PUBLIC_ORIGIN", "")

	request, err := http.NewRequest(http.MethodPost, "http://127.0.0.1/api/test", nil)
	if err != nil {
		t.Fatalf("create request: %v", err)
	}
	setLocalRequestHeaders(request)

	wantAuthorization := "Basic " + base64.StdEncoding.EncodeToString([]byte("reviewer:long-test-password"))
	if request.Header.Get("Authorization") != wantAuthorization {
		t.Fatalf("unexpected Authorization header: %q", request.Header.Get("Authorization"))
	}
	if request.Header.Get("Origin") != "https://demo.onrender.com" {
		t.Fatalf("unexpected Origin header: %q", request.Header.Get("Origin"))
	}
}

func TestRunLoadTestSendsConfiguredRequestsAndReportsProgress(t *testing.T) {
	var received atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(writer http.ResponseWriter, request *http.Request) {
		if request.Method != http.MethodPost || request.Header.Get("Content-Type") != "application/json" {
			t.Errorf("unexpected request: %s %s", request.Method, request.URL.Path)
		}
		var product productRequest
		if err := json.NewDecoder(request.Body).Decode(&product); err != nil {
			t.Errorf("decode product request: %v", err)
		}
		if product.ProductName != "sample" || product.PriceYen != 250 {
			t.Errorf("unexpected product request: %+v", product)
		}
		received.Add(1)
		writer.Header().Set("Content-Type", "application/json")
		writer.WriteHeader(http.StatusCreated)
		_, _ = io.WriteString(writer, `{"product":{"id":"created-id","created_at":"2026-12-14T00:00:00Z"}}`)
	}))
	defer server.Close()

	config := loadConfig{
		Endpoint:    server.URL + "/api/products",
		TargetRPS:   6,
		Concurrency: 2,
		ProductName: "sample",
		PriceYen:    250,
	}
	var progress []loadProgress
	var progressMu sync.Mutex
	results, err := runLoadTest(context.Background(), config, server.Client(), func(event loadProgress) {
		progressMu.Lock()
		progress = append(progress, event)
		progressMu.Unlock()
	})
	if err != nil {
		t.Fatalf("runLoadTest returned an error: %v", err)
	}
	if received.Load() != 6 {
		t.Fatalf("received %d requests, want 6", received.Load())
	}
	if len(results) != 6 || !results[0].Succeeded || results[0].ProductID != "created-id" {
		t.Fatalf("unexpected request details: %+v", results)
	}
	if len(progress) == 0 || len(progress) > 101 {
		t.Fatalf("received %d progress events, want 1-101", len(progress))
	}
	last := progress[len(progress)-1]
	if last.Completed != 6 || last.Succeeded != 6 || last.Failed != 0 || last.P95LatencyMS < 0 {
		t.Fatalf("unexpected final progress: %+v", last)
	}
	if last.TargetRPS != 6 || last.SuccessfulRPS <= 0 {
		t.Fatalf("unexpected throughput metrics: %+v", last)
	}
}

func TestRunLoadTestHandlesTenThousandRequests(t *testing.T) {
	var received atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(writer http.ResponseWriter, _ *http.Request) {
		received.Add(1)
		writer.Header().Set("Content-Type", "application/json")
		writer.WriteHeader(http.StatusCreated)
		_, _ = io.WriteString(writer, `{"product":{"id":"created-id","created_at":"2026-12-14T00:00:00Z"}}`)
	}))
	defer server.Close()

	config := loadConfig{
		Endpoint:    server.URL + "/api/products",
		TargetRPS:   maxLoadTestRPS,
		Concurrency: 128,
		ProductName: "sample",
		PriceYen:    250,
	}
	var last loadProgress
	transport := &http.Transport{
		MaxIdleConns:        config.Concurrency,
		MaxIdleConnsPerHost: config.Concurrency,
		MaxConnsPerHost:     config.Concurrency,
	}
	defer transport.CloseIdleConnections()
	results, err := runLoadTest(context.Background(), config, &http.Client{Transport: transport}, func(event loadProgress) {
		last = event
	})
	if err != nil {
		t.Fatalf("runLoadTest returned an error: %v", err)
	}
	if received.Load() != maxLoadTestRPS {
		t.Fatalf("received %d requests, want %d", received.Load(), maxLoadTestRPS)
	}
	if len(results) != maxLoadTestRPS {
		t.Fatalf("received %d result records, want %d", len(results), maxLoadTestRPS)
	}
	if last.Completed != maxLoadTestRPS || last.Failed != 0 || last.P95LatencyMS < 0 {
		t.Fatalf("unexpected final progress: %+v", last)
	}
}

func TestRunLoadTestRecordsFailuresAndResponseDetails(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(writer http.ResponseWriter, _ *http.Request) {
		if calls.Add(1) == 1 {
			writer.Header().Set("Content-Type", "application/json")
			writer.WriteHeader(http.StatusCreated)
			_, _ = io.WriteString(writer, `{"product":{"id":"success-id","created_at":"2026-12-14T00:00:00Z"}}`)
			return
		}
		writer.Header().Set("Content-Type", "application/json")
		writer.WriteHeader(http.StatusBadRequest)
		_, _ = io.WriteString(writer, `{"error":"invalid product"}`)
	}))
	defer server.Close()

	results, err := runLoadTest(
		context.Background(),
		loadConfig{
			Endpoint:    server.URL + "/api/products",
			TargetRPS:   2,
			Concurrency: 1,
			ProductName: "sample",
			PriceYen:    250,
		},
		server.Client(),
		func(loadProgress) {},
	)
	if err != nil {
		t.Fatalf("runLoadTest returned an error: %v", err)
	}
	if len(results) != 2 || !results[0].Succeeded || results[1].Succeeded {
		t.Fatalf("unexpected request outcomes: %+v", results)
	}
	if results[0].ProductID != "success-id" || results[0].StatusCode != http.StatusCreated {
		t.Fatalf("success response details were not recorded: %+v", results[0])
	}
	if results[1].StatusCode != http.StatusBadRequest || results[1].Error != "HTTP 400: invalid product" {
		t.Fatalf("failure response details were not recorded: %+v", results[1])
	}
}

func TestValidateLoadConfigRejectsNonLocalEndpoint(t *testing.T) {
	config := loadConfig{
		Endpoint:    "https://example.com/api/products",
		TargetRPS:   1,
		Concurrency: 1,
		ProductName: "sample",
	}
	if err := validateLoadConfig(config); err == nil {
		t.Fatal("expected non-local endpoint to be rejected")
	}
}

func TestRunReservationRaceTestAllowsOneWinnerAndRejectsOtherAttempts(t *testing.T) {
	var winners atomic.Int32
	var conflicts atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(writer http.ResponseWriter, request *http.Request) {
		var attempt reservationRaceRequest
		if err := json.NewDecoder(request.Body).Decode(&attempt); err != nil {
			t.Errorf("decode race request: %v", err)
		}
		if attempt.RaceID != "test-run" || attempt.Attempt < 1 || attempt.Attempt > 50 {
			t.Errorf("unexpected race request: %+v", attempt)
		}
		if winners.CompareAndSwap(0, 1) {
			writer.WriteHeader(http.StatusCreated)
			return
		}
		conflicts.Add(1)
		writer.WriteHeader(http.StatusConflict)
	}))
	defer server.Close()

	var last loadProgress
	results, err := runReservationRaceTest(
		context.Background(),
		loadConfig{
			Endpoint:    server.URL + "/api/reservation-race/test-run/attempt",
			TargetRPS:   50,
			Concurrency: 50,
			RaceID:      "test-run",
		},
		server.Client(),
		func(event loadProgress) { last = event },
	)
	if err != nil {
		t.Fatalf("runReservationRaceTest returned an error: %v", err)
	}
	if len(results) != 50 || winners.Load() != 1 || conflicts.Load() != 49 {
		t.Fatalf("unexpected race outcome: winners=%d conflicts=%d results=%d", winners.Load(), conflicts.Load(), len(results))
	}
	if last.Completed != 50 || last.Succeeded != 1 || last.Conflicts != 49 || last.Failed != 0 || !last.TargetReached {
		t.Fatalf("unexpected final progress: %+v", last)
	}
}

func TestRunReservationRaceTestRejectsNonLocalEndpoint(t *testing.T) {
	_, err := runReservationRaceTest(
		context.Background(),
		loadConfig{
			Endpoint:    "https://example.com/api/reservation-race/test-run/attempt",
			TargetRPS:   2,
			Concurrency: 2,
			RaceID:      "test-run",
		},
		&http.Client{},
		func(loadProgress) {},
	)
	if err == nil {
		t.Fatal("expected non-local endpoint to be rejected")
	}
}
