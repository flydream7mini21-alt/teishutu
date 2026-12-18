package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"sort"
	"strings"
	"sync"
	"time"
)

type loadConfig struct {
	Endpoint    string
	TargetRPS   int
	Concurrency int
	ProductName string
	PriceYen    int64
	RaceID      string
}

type productRequest struct {
	ProductName string `json:"product_name"`
	PriceYen    int64  `json:"price_yen"`
}

type requestResult struct {
	Number      int     `json:"number"`
	ProductName string  `json:"product_name"`
	PriceYen    int64   `json:"price_yen"`
	Succeeded   bool    `json:"succeeded"`
	StatusCode  int     `json:"status_code"`
	LatencyMS   float64 `json:"latency_ms"`
	ProductID   string  `json:"product_id,omitempty"`
	CreatedAt   string  `json:"created_at,omitempty"`
	Error       string  `json:"error,omitempty"`
}

type loadProgress struct {
	Type              string  `json:"type"`
	Completed         int     `json:"completed"`
	Total             int     `json:"total"`
	Succeeded         int     `json:"succeeded"`
	Failed            int     `json:"failed"`
	Conflicts         int     `json:"conflicts,omitempty"`
	TargetRPS         int     `json:"target_rps"`
	AverageLatencyMS  float64 `json:"average_latency_ms"`
	P95LatencyMS      float64 `json:"p95_latency_ms"`
	RequestsPerSecond float64 `json:"requests_per_second"`
	SuccessfulRPS     float64 `json:"successful_requests_per_second"`
	ElapsedSeconds    float64 `json:"elapsed_seconds"`
	TargetReached     bool    `json:"target_reached"`
	Message           string  `json:"message,omitempty"`
}

type reservationRaceRequest struct {
	RaceID  string `json:"race_id"`
	Attempt int    `json:"attempt"`
}

type reservationRaceResult struct {
	Number     int     `json:"number"`
	Won        bool    `json:"won"`
	Conflict   bool    `json:"conflict"`
	StatusCode int     `json:"status_code"`
	LatencyMS  float64 `json:"latency_ms"`
	Error      string  `json:"error,omitempty"`
}

const maxLoadTestRPS = 10_000
const maxConcurrency = 512
const maxReservationRaceAttempts = 500

func validateLoadConfig(config loadConfig) error {
	endpoint, err := url.ParseRequestURI(config.Endpoint)
	if err != nil || endpoint.Scheme != "http" || (endpoint.Hostname() != "127.0.0.1" && endpoint.Hostname() != "localhost") {
		return errors.New("負荷テストの接続先はこのPC上のHTTPサーバーに限られます")
	}
	if endpoint.Path != "/api/products" || endpoint.RawQuery != "" {
		return errors.New("接続先は /api/products にしてください")
	}
	if config.TargetRPS < 1 || config.TargetRPS > maxLoadTestRPS {
		return fmt.Errorf("目標RPSは1〜%dで指定してください", maxLoadTestRPS)
	}
	if config.Concurrency < 1 || config.Concurrency > maxConcurrency {
		return fmt.Errorf("同時実行数は1〜%dで指定してください", maxConcurrency)
	}
	if name := strings.TrimSpace(config.ProductName); name == "" || len([]rune(name)) > 120 {
		return errors.New("商品名は1〜120文字で指定してください")
	}
	if config.PriceYen < 0 || config.PriceYen > 1000000000 {
		return errors.New("価格は0〜1,000,000,000円で指定してください")
	}
	return nil
}

func setLocalRequestHeaders(request *http.Request) {
	request.Header.Set("Content-Type", "application/json")
	username := os.Getenv("DEMO_USERNAME")
	password := os.Getenv("DEMO_PASSWORD")
	if username != "" && password != "" {
		request.SetBasicAuth(username, password)
	}
	origin := os.Getenv("PUBLIC_ORIGIN")
	if origin == "" {
		if hostname := os.Getenv("RENDER_EXTERNAL_HOSTNAME"); hostname != "" {
			origin = "https://" + hostname
		}
	}
	if origin != "" {
		request.Header.Set("Origin", origin)
	}
}

func runLoadTest(ctx context.Context, config loadConfig, client *http.Client, emit func(loadProgress)) ([]requestResult, error) {
	if err := validateLoadConfig(config); err != nil {
		return nil, err
	}
	if client == nil || emit == nil {
		return nil, errors.New("HTTPクライアントと進捗通知先が必要です")
	}
	return runProductLoadTest(ctx, config, client, emit)
}

func runReservationRaceTest(ctx context.Context, config loadConfig, client *http.Client, emit func(loadProgress)) ([]reservationRaceResult, error) {
	endpoint, err := url.ParseRequestURI(config.Endpoint)
	if err != nil || endpoint.Scheme != "http" || (endpoint.Hostname() != "127.0.0.1" && endpoint.Hostname() != "localhost") {
		return nil, errors.New("予約競合テストの接続先はこのPC上のHTTPサーバーに限られます")
	}
	if !strings.HasPrefix(endpoint.Path, "/api/reservation-race/") || !strings.HasSuffix(endpoint.Path, "/attempt") || endpoint.RawQuery != "" {
		return nil, errors.New("接続先はローカル予約競合テストAPIにしてください")
	}
	if config.TargetRPS < 2 || config.TargetRPS > maxReservationRaceAttempts {
		return nil, fmt.Errorf("同時アクセス数は2〜%dで指定してください", maxReservationRaceAttempts)
	}
	if config.Concurrency < 1 || config.Concurrency > min(config.TargetRPS, maxConcurrency) {
		return nil, errors.New("同時実行数は1〜アクセス数の範囲で指定してください")
	}
	if config.RaceID == "" || client == nil || emit == nil {
		return nil, errors.New("競合テストID・HTTPクライアント・進捗通知先が必要です")
	}

	total := config.TargetRPS
	progressInterval := max(1, total/100)
	started := time.Now()
	results := make([]reservationRaceResult, total)
	latencies := make([]time.Duration, 0, total)
	var totalLatency time.Duration
	var completed, winners, conflicts, failed int
	var mu sync.Mutex
	var workers sync.WaitGroup
	jobs := make(chan int)

	for worker := 0; worker < config.Concurrency; worker++ {
		workers.Add(1)
		go func() {
			defer workers.Done()
			for attempt := range jobs {
				result := reservationRaceResult{Number: attempt + 1}
				requestStarted := time.Now()
				payload, marshalErr := json.Marshal(reservationRaceRequest{
					RaceID:  config.RaceID,
					Attempt: attempt + 1,
				})
				var requestErr error
				if marshalErr != nil {
					requestErr = fmt.Errorf("予約テストデータを作成できませんでした: %w", marshalErr)
				} else {
					request, requestErr := http.NewRequestWithContext(
						ctx,
						http.MethodPost,
						config.Endpoint,
						strings.NewReader(string(payload)),
					)
					if requestErr == nil {
						setLocalRequestHeaders(request)
						var response *http.Response
						response, requestErr = client.Do(request)
						if response != nil {
							result.StatusCode = response.StatusCode
							if response.StatusCode == http.StatusCreated {
								result.Won = true
							} else if response.StatusCode == http.StatusConflict {
								result.Conflict = true
							} else {
								body, readErr := io.ReadAll(io.LimitReader(response.Body, 1024))
								if readErr != nil {
									requestErr = fmt.Errorf("HTTP %d応答を読み取れませんでした: %w", response.StatusCode, readErr)
								} else {
									var errorResponse struct {
										Error string `json:"error"`
									}
									if json.Unmarshal(body, &errorResponse) == nil && errorResponse.Error != "" {
										requestErr = fmt.Errorf("HTTP %d: %s", response.StatusCode, errorResponse.Error)
									} else {
										requestErr = fmt.Errorf("HTTP %d: %s", response.StatusCode, strings.TrimSpace(string(body)))
									}
								}
							}
							response.Body.Close()
						}
					}
				}
				latency := time.Since(requestStarted)
				result.LatencyMS = float64(latency.Microseconds()) / 1000
				if requestErr != nil {
					result.Error = requestErr.Error()
				}
				results[attempt] = result

				mu.Lock()
				completed++
				latencies = append(latencies, latency)
				totalLatency += latency
				if result.Won {
					winners++
				} else if result.Conflict {
					conflicts++
				} else {
					failed++
				}
				elapsed := time.Since(started)
				progress := loadProgress{
					Type:              "progress",
					Completed:         completed,
					Total:             total,
					Succeeded:         winners,
					Failed:            failed,
					Conflicts:         conflicts,
					TargetRPS:         total,
					AverageLatencyMS:  float64(totalLatency.Microseconds()) / 1000 / float64(completed),
					P95LatencyMS:      percentile95(latencies),
					RequestsPerSecond: float64(completed) / elapsed.Seconds(),
					SuccessfulRPS:     float64(winners) / elapsed.Seconds(),
					ElapsedSeconds:    elapsed.Seconds(),
					TargetReached:     winners == 1 && failed == 0 && conflicts == total-1,
					Message:           fmt.Sprintf("%d / %d 件完了・予約成功 %d 件・競合拒否 %d 件", completed, total, winners, conflicts),
				}
				if completed%progressInterval == 0 || completed == total {
					emit(progress)
				}
				mu.Unlock()
			}
		}()
	}
	go func() {
		defer close(jobs)
		for attempt := 0; attempt < total; attempt++ {
			select {
			case jobs <- attempt:
			case <-ctx.Done():
				return
			}
		}
	}()
	workers.Wait()
	if err := ctx.Err(); err != nil {
		return results, err
	}
	return results, nil
}

func runProductLoadTest(ctx context.Context, config loadConfig, client *http.Client, emit func(loadProgress)) ([]requestResult, error) {
	payload, err := json.Marshal(productRequest{
		ProductName: strings.TrimSpace(config.ProductName),
		PriceYen:    config.PriceYen,
	})
	if err != nil {
		return nil, fmt.Errorf("商品データを作成できませんでした: %w", err)
	}
	requestBody := string(payload)

	total := config.TargetRPS
	progressInterval := max(1, total/100)
	started := time.Now()
	var mu sync.Mutex
	latencies := make([]time.Duration, 0, total)
	var totalLatency time.Duration
	completed := 0
	succeeded := 0
	failed := 0
	results := make([]requestResult, total)
	var workers sync.WaitGroup

	jobs := make(chan int)
	for worker := 0; worker < config.Concurrency; worker++ {
		workers.Add(1)
		go func() {
			defer workers.Done()
			for requestNumber := range jobs {
				result := requestResult{
					Number:      requestNumber + 1,
					ProductName: strings.TrimSpace(config.ProductName),
					PriceYen:    config.PriceYen,
				}
				requestStarted := time.Now()
				request, requestErr := http.NewRequestWithContext(
					ctx,
					http.MethodPost,
					config.Endpoint,
					strings.NewReader(requestBody),
				)
				if requestErr == nil {
					setLocalRequestHeaders(request)
					var response *http.Response
					response, requestErr = client.Do(request)
					if response != nil {
						result.StatusCode = response.StatusCode
						if response.StatusCode < http.StatusOK || response.StatusCode >= http.StatusMultipleChoices {
							responseBody, readErr := io.ReadAll(io.LimitReader(response.Body, 1024))
							if readErr != nil {
								requestErr = fmt.Errorf("HTTP %d応答を読み取れませんでした: %w", response.StatusCode, readErr)
							} else {
								var errorResponse struct {
									Error string `json:"error"`
								}
								if json.Unmarshal(responseBody, &errorResponse) == nil && errorResponse.Error != "" {
									requestErr = fmt.Errorf("HTTP %d: %s", response.StatusCode, errorResponse.Error)
								} else {
									requestErr = fmt.Errorf("HTTP %d: %s", response.StatusCode, strings.TrimSpace(string(responseBody)))
								}
							}
						} else {
							var successResponse struct {
								Product struct {
									ID        string `json:"id"`
									CreatedAt string `json:"created_at"`
								} `json:"product"`
							}
							if decodeErr := json.NewDecoder(response.Body).Decode(&successResponse); decodeErr != nil {
								requestErr = fmt.Errorf("HTTP %d応答を解析できませんでした: %w", response.StatusCode, decodeErr)
							} else if successResponse.Product.ID == "" {
								requestErr = errors.New("登録応答に商品IDがありません")
							} else {
								result.ProductID = successResponse.Product.ID
								result.CreatedAt = successResponse.Product.CreatedAt
							}
						}
						response.Body.Close()
					}
				}
				latency := time.Since(requestStarted)
				result.LatencyMS = float64(latency.Microseconds()) / 1000
				if requestErr != nil {
					result.Error = requestErr.Error()
				} else {
					result.Succeeded = true
				}
				results[requestNumber] = result

				mu.Lock()
				completed++
				latencies = append(latencies, latency)
				totalLatency += latency
				if requestErr != nil {
					failed++
				} else {
					succeeded++
				}
				elapsed := time.Since(started)
				progress := loadProgress{
					Type:              "progress",
					Completed:         completed,
					Total:             total,
					Succeeded:         succeeded,
					Failed:            failed,
					TargetRPS:         config.TargetRPS,
					AverageLatencyMS:  float64(totalLatency.Microseconds()) / 1000 / float64(completed),
					RequestsPerSecond: float64(completed) / elapsed.Seconds(),
					SuccessfulRPS:     float64(succeeded) / elapsed.Seconds(),
					ElapsedSeconds:    elapsed.Seconds(),
					Message:           fmt.Sprintf("%d / %d リクエスト完了", completed, total),
				}
				if completed == total {
					progress.P95LatencyMS = percentile95(latencies)
					progress.TargetReached = progress.SuccessfulRPS >= float64(config.TargetRPS)
				}
				if completed%progressInterval == 0 || completed == total {
					emit(progress)
				}
				mu.Unlock()
			}
		}()
	}
	go func() {
		defer close(jobs)
		for requestNumber := 0; requestNumber < total; requestNumber++ {
			select {
			case jobs <- requestNumber:
			case <-ctx.Done():
				return
			}
		}
	}()
	workers.Wait()
	if err := ctx.Err(); err != nil {
		return results, err
	}
	return results, nil
}

func percentile95(latencies []time.Duration) float64 {
	sorted := append([]time.Duration(nil), latencies...)
	sort.Slice(sorted, func(i, j int) bool { return sorted[i] < sorted[j] })
	index := (95*len(sorted)+99)/100 - 1
	return float64(sorted[index].Microseconds()) / 1000
}

func main() {
	config := loadConfig{}
	mode := flag.String("mode", "products", "test mode: products or reservation-race")
	flag.StringVar(&config.Endpoint, "endpoint", "http://127.0.0.1:8765/api/products", "local product API endpoint")
	flag.IntVar(&config.TargetRPS, "target-rps", maxLoadTestRPS, "target requests in a one-second test (1-10000)")
	flag.IntVar(&config.Concurrency, "concurrency", maxConcurrency, "maximum concurrent requests (1-512)")
	flag.StringVar(&config.ProductName, "product-name", "", "product name to submit")
	flag.Int64Var(&config.PriceYen, "price-yen", 0, "product price in yen")
	flag.StringVar(&config.RaceID, "race-id", "", "isolated reservation race test ID")
	flag.Parse()

	encoder := json.NewEncoder(os.Stdout)
	transport := &http.Transport{
		MaxIdleConns:        config.Concurrency,
		MaxIdleConnsPerHost: config.Concurrency,
		MaxConnsPerHost:     config.Concurrency,
		IdleConnTimeout:     90 * time.Second,
		DisableCompression:  true,
	}
	defer transport.CloseIdleConnections()
	client := &http.Client{Timeout: 30 * time.Second, Transport: transport}
	emit := func(progress loadProgress) {
		if encodeErr := encoder.Encode(progress); encodeErr != nil {
			fmt.Fprintln(os.Stderr, "failed to encode progress:", encodeErr)
		}
	}
	var results any
	var err error
	switch *mode {
	case "products":
		results, err = runLoadTest(context.Background(), config, client, emit)
	case "reservation-race":
		results, err = runReservationRaceTest(context.Background(), config, client, emit)
	default:
		err = fmt.Errorf("unknown test mode: %s", *mode)
	}
	if results != nil {
		if encodeErr := encoder.Encode(map[string]any{"type": "details", "results": results}); encodeErr != nil {
			fmt.Fprintln(os.Stderr, "failed to encode request details:", encodeErr)
			os.Exit(1)
		}
	}
	if err != nil {
		_ = encoder.Encode(map[string]string{"type": "error", "message": err.Error()})
		os.Exit(1)
	}
}
