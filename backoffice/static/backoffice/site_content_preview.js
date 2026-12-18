(() => {
  "use strict";

  const form = document.querySelector("[data-site-preview]");
  if (!form) return;

  const preview = form.querySelector(".management-site-preview");
  const language = form.querySelector("#site-preview-language");
  const title = preview.querySelector("[data-preview-title]");
  const body = preview.querySelector("[data-preview-body]");
  const card = preview.querySelector("[data-preview-card]");
  const image = preview.querySelector("[data-preview-image]");
  const upload = form.querySelector("[data-site-upload]");
  const clearImage = form.querySelector("[data-site-clear-image]");
  const error = form.querySelector("[data-preview-error]");
  const fileName = form.querySelector("[data-preview-file-name]");
  const imageLabel = preview.querySelector("[data-preview-image-label]");
  const types = /\.(?:gif|jpe?g|png|webp)$/i;

  let selectedUrl = "";
  let imageRequest = 0;

  function fieldValue(name) {
    return (form.elements.namedItem(name + "_" + language.value) ||
      form.elements.namedItem(name))?.value || "";
  }

  function showText() {
    card.lang = language.value;
    title.textContent = fieldValue(preview.dataset.previewTitleField);
    body.textContent = fieldValue(preview.dataset.previewBodyField);
    if (image) image.alt = fieldValue("image_alt");
  }

  function showImage() {
    const currentUrl = clearImage?.checked ? preview.dataset.previewFallbackImage : preview.dataset.previewCurrentImage;
    const url = selectedUrl || currentUrl;
    if (url) image.src = url;
    else image.removeAttribute("src");
    image.hidden = !url;
    imageLabel.textContent = selectedUrl
      ? preview.dataset.previewSelectedLabel
      : url ? preview.dataset.previewCurrentLabel : preview.dataset.previewEmptyLabel;
  }

  function showError(text) {
    error.textContent = text;
    error.hidden = !text;
  }

  async function checkImage() {
    const request = ++imageRequest;
    if (selectedUrl) URL.revokeObjectURL(selectedUrl);
    selectedUrl = "";
    showError("");
    showImage();

    const file = upload.files[0];
    fileName.textContent = file?.name || "";
    if (!file) return;
    if (!types.test(file.name)) {
      showError(preview.dataset.previewTypeError);
      return;
    }
    if (file.size > Number(preview.dataset.previewMaxBytes)) {
      showError(preview.dataset.previewSizeError);
      return;
    }

    const url = URL.createObjectURL(file);
    const candidate = new Image();
    candidate.src = url;
    try {
      await candidate.decode();
    } catch {
      URL.revokeObjectURL(url);
      if (request === imageRequest) showError(preview.dataset.previewReadError);
      return;
    }
    if (request !== imageRequest) {
      URL.revokeObjectURL(url);
      return;
    }
    selectedUrl = url;
    showImage();
  }

  preview.querySelector("[data-preview-language-picker]").hidden = false;
  language.addEventListener("change", showText);
  form.addEventListener("input", showText);
  if (!upload) return;
  upload.addEventListener("change", () => {
    if (clearImage && upload.files.length) clearImage.checked = false;
    checkImage();
  });
  clearImage?.addEventListener("change", () => {
    upload.value = "";
    checkImage();
  });
  form.addEventListener("submit", (event) => {
    if (!error.hidden) {
      event.preventDefault();
      upload.focus();
    }
  });
  showImage();
})();
