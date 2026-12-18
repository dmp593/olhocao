const messagesContainer = document.getElementById("messages-container");

if (messagesContainer) {
  for (const button of messagesContainer.querySelectorAll("[data-dismiss-message]")) {
    button.addEventListener("click", () => {
      const message = button.parentElement;
      const adjacent = message.nextElementSibling || message.previousElementSibling;
      const focusTarget = adjacent?.querySelector("[data-dismiss-message]") ||
        document.getElementById("main-content");
      const restoreFocus = document.activeElement === button;

      message.remove();
      if (!messagesContainer.children.length) messagesContainer.remove();
      if (restoreFocus) focusTarget?.focus({ preventScroll: true });
    });
    button.hidden = false;
  }
}
