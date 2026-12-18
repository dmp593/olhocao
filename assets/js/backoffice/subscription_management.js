const subscriptionForm = document.querySelector("[data-subscription-management]");

if (subscriptionForm) {
  const action = subscriptionForm.elements.namedItem("action");
  const help = subscriptionForm.querySelector("[data-action-help]");
  const guide = subscriptionForm.querySelector("[data-action-guide]");
  const resumeDate = subscriptionForm.querySelector("[data-resume-date]");
  const dateInput = subscriptionForm.elements.namedItem("resume_at");
  const actionDescriptions = new Map(
    Array.from(guide.querySelectorAll("[data-action-value]"), (item) => [
      item.dataset.actionValue,
      item.textContent.trim(),
    ]),
  );

  function showSelectedAction({ keepErrors = false } = {}) {
    const description = actionDescriptions.get(action.value) || help.dataset.actionHelp;
    if (help.textContent !== description) {
      help.textContent = description;
    }

    if (resumeDate) {
      const needsDate = action.value === "resume";
      resumeDate.hidden = !needsDate && !(keepErrors && dateInput.hasAttribute("aria-invalid"));
      dateInput.required = needsDate;
    }
  }

  showSelectedAction({ keepErrors: true });
  guide.hidden = true;
  action.addEventListener("change", () => showSelectedAction());
}
