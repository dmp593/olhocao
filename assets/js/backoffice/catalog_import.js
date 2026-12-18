(() => {
  "use strict";

  const form = document.querySelector("[data-import-form]");
  const mode = form?.elements.namedItem("sale_mode");
  if (!mode) return;

  const fields = form.querySelectorAll("[data-import-sale-mode]");
  function updateTerms() {
    for (const field of fields) {
      field.hidden = field.dataset.importSaleMode !== mode.value;
      for (const input of field.querySelectorAll("input, select")) input.disabled = field.hidden;
    }
  }

  mode.addEventListener("change", updateTerms);
  updateTerms();
})();
