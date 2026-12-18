const assert = require("node:assert/strict");
const navigation = require("../static/experiment-navigation.js");

const experimentId = "e31ca1e6-5fde-4f63-aba4-c67e87d988fb";
const flows = [
  ["migration", "migration-experiment", "migration", "/migration.html"],
  ["migration", "reservation-migration-experiment", "reservation", "/migration.html"],
  ["reservations", "reservation-booking-experiment", "reservation", "/reservations.html"],
  ["reservations", "reservation-experiment", "reservation", "/reservations.html"],
  ["reservations", "load-experiment", "load-test", "/reservations.html"]
];

for (const [source, selector, activity, path] of flows) {
  const createContext = navigation.readCreateContext(
    `?source=${source}&selector=${selector}`
  );
  assert.equal(createContext.activity, activity);

  const returnUrl = navigation.buildReturnUrl(createContext, experimentId);
  assert.ok(returnUrl.startsWith(`${path}?`));
  const returnContext = navigation.readReturnContext(
    new URL(returnUrl, "http://127.0.0.1").search,
    source
  );
  assert.equal(returnContext.selector, selector);

  const select = { value: "", options: [{ value: experimentId }] };
  assert.equal(
    navigation.selectReturnedExperiment(returnContext, [{
      id: experimentId,
      activity,
      status: "planned"
    }], select),
    true
  );
  assert.equal(select.value, experimentId);
}

assert.equal(navigation.readCreateContext(""), null);
assert.equal(
  navigation.readCreateContext("?source=https%3A%2F%2Fevil.example&selector=load-experiment"),
  null
);
assert.equal(
  navigation.readCreateContext("?source=migration&selector=load-experiment"),
  null
);
assert.equal(
  navigation.readReturnContext(
    `?experimentId=${experimentId}&selector=reservation-experiment`,
    "migration"
  ),
  null
);
assert.equal(
  navigation.buildReturnUrl(
    { sourcePage: "migration", page: "migration", selector: "migration-experiment", activity: "migration", path: "//evil.example" },
    experimentId
  ),
  "/migration.html?experimentId=e31ca1e6-5fde-4f63-aba4-c67e87d988fb&selector=migration-experiment"
);
assert.equal(
  navigation.buildReturnUrl(
    navigation.readCreateContext("?source=reservations&selector=reservation-experiment"),
    "not-a-uuid"
  ),
  null
);

const staleContext = navigation.readReturnContext(
  `?experimentId=${experimentId}&selector=reservation-experiment`,
  "reservations"
);
const staleSelect = { value: "", options: [{ value: experimentId }] };
assert.equal(
  navigation.selectReturnedExperiment(staleContext, [], staleSelect),
  false
);
assert.equal(staleSelect.value, "");

console.log("Experiment navigation tests passed.");
