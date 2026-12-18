"use strict";

for (const form of document.querySelectorAll("[data-service-action-form]")) {
  const action = form.elements.namedItem("action");
  const override = form.elements.namedItem("override_policy");
  const groups = form.querySelectorAll("[data-service-actions]");

  function showFields(showErrors = false) {
    for (const group of groups) {
      const actions = group.dataset.serviceActions.split(" ");
      const hasErrors = showErrors && group.hasAttribute("data-service-action-errors");
      group.hidden = group.disabled = !actions.includes(action.value) && !hasErrors;
    }
  }

  action.addEventListener("change", () => {
    override.checked = false;
    showFields();
  });
  showFields(true);
}
