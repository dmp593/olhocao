(() => {
  const picker = document.querySelector("[data-optional-service-picker]");
  if (!picker) return;

  const choices = [...picker.querySelectorAll('input[name="add_on_ids"]')];
  const status = picker.querySelector("[data-optional-service-status]");
  const initialIds = new Set((picker.dataset.initialIds || "").split(",").filter(Boolean));

  if (status) {
    const updateStatus = () => {
      const hasChanges = choices.some(choice => choice.checked !== initialIds.has(choice.value));
      status.textContent = hasChanges ? picker.dataset.dirtyMessage : "";
    };
    picker.addEventListener("change", updateStatus);
    updateStatus();
  }

  const searchGroup = picker.querySelector("[data-extra-search-group]");
  if (!searchGroup) return;

  const searchInput = picker.querySelector("[data-optional-service-search]");
  const resultsEmpty = picker.querySelector("[data-extra-search-empty]");
  const cards = [...picker.querySelectorAll("[data-optional-service-card]")];
  const editableCards = cards.filter(card => card.querySelector('input[name="add_on_ids"]'));

  searchGroup.hidden = false;
  searchInput.addEventListener("input", () => {
    const query = searchInput.value.trim().toLocaleLowerCase();
    for (const card of editableCards) {
      card.hidden = !card.dataset.searchText.toLocaleLowerCase().includes(query);
    }
    resultsEmpty.hidden = editableCards.some(card => !card.hidden);
  });
})();
