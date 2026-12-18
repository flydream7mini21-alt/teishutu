(function (global) {
  "use strict";

  const targets = [
    { sourcePage: "migration", page: "migration", selector: "migration-experiment", activity: "migration", path: "/migration.html" },
    { sourcePage: "migration", page: "migration", selector: "reservation-migration-experiment", activity: "reservation", path: "/migration.html" },
    { sourcePage: "reservations", page: "reservations", selector: "reservation-booking-experiment", activity: "reservation", path: "/reservations.html" },
    { sourcePage: "reservations", page: "reservations", selector: "reservation-experiment", activity: "reservation", path: "/reservations.html" },
    { sourcePage: "reservations", page: "reservations", selector: "load-experiment", activity: "load-test", path: "/reservations.html" }
  ];
  const experimentIdPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

  function findTarget(sourcePage, selector) {
    return targets.find(target =>
      target.sourcePage === sourcePage && target.selector === selector
    ) || null;
  }

  function readCreateContext(search) {
    const params = new URLSearchParams(search);
    const target = findTarget(params.get("source"), params.get("selector"));
    return target ? { ...target } : null;
  }

  function buildReturnUrl(context, experimentId) {
    if (!context || !experimentIdPattern.test(experimentId || "")) return null;
    const target = findTarget(context.sourcePage, context.selector);
    if (!target || target.activity !== context.activity || target.page !== context.page) return null;
    return `${target.path}?experimentId=${encodeURIComponent(experimentId)}&selector=${encodeURIComponent(target.selector)}`;
  }

  function readReturnContext(search, page) {
    const params = new URLSearchParams(search);
    const selector = params.get("selector");
    const target = targets.find(item => item.selector === selector && item.page === page);
    const experimentId = params.get("experimentId");
    if (!target || !experimentIdPattern.test(experimentId || "")) return null;
    return { ...target, experimentId };
  }

  function selectReturnedExperiment(context, experiments, select) {
    if (!context || !select) return false;
    const experiment = experiments.find(item =>
      item.id === context.experimentId &&
      item.activity === context.activity &&
      item.status === "planned"
    );
    if (!experiment || !Array.from(select.options || []).some(option => option.value === experiment.id)) {
      return false;
    }
    select.value = experiment.id;
    return select.value === experiment.id;
  }

  const navigation = Object.freeze({
    readCreateContext,
    buildReturnUrl,
    readReturnContext,
    selectReturnedExperiment
  });
  global.experimentNavigation = navigation;
  if (typeof module !== "undefined" && module.exports) module.exports = navigation;
})(typeof window !== "undefined" ? window : globalThis);
