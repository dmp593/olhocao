document.querySelectorAll("form[data-schedule-form]").forEach((form) => {
  const service = form.querySelector("select[name='catalog_type']");
  const groups = form.querySelectorAll("[data-schedule-level-group]");
  const chooseService = form.querySelector("[data-schedule-choose-service]");
  const noLevels = form.querySelector("[data-schedule-no-levels]");
  if (!service || !chooseService || !noLevels) return;

  const updateLevelChoices = () => {
    let hasLevels = false;
    groups.forEach((group) => {
      const isSelectedService = group.dataset.scheduleLevelGroup === service.value;
      group.hidden = !isSelectedService;
      group.disabled = !isSelectedService;
      hasLevels = hasLevels || isSelectedService;
    });
    chooseService.hidden = Boolean(service.value);
    noLevels.hidden = !service.value || hasLevels;
  };

  service.addEventListener("change", updateLevelChoices);
  updateLevelChoices();
});
