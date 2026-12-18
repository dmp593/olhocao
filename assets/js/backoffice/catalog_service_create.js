const serviceForm = document.querySelector("[data-guided-service]");
if (serviceForm) {
  const saleMode = serviceForm.elements.sale_mode;
  const schedule = serviceForm.elements.add_schedule;
  const scheduleDetails = serviceForm.querySelector("[data-guided-schedule-details]");

  const toggleFields = (region, visible) => {
    region.hidden = !visible;
    region.querySelectorAll("input, select, textarea").forEach((field) => {
      field.disabled = !visible;
    });
  };

  const updateForm = () => {
    serviceForm.querySelectorAll("[data-show-sale-mode]").forEach((region) => {
      toggleFields(region, saleMode.value === region.dataset.showSaleMode);
    });
    if (scheduleDetails) toggleFields(scheduleDetails, schedule.checked);
  };

  saleMode.addEventListener("change", updateForm);
  schedule?.addEventListener("change", updateForm);
  updateForm();
}
