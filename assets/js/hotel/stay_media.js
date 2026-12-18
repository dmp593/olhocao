const mediaChunkSize = 5 * 1024 * 1024;

function csrfToken() {
  const pageToken = document.querySelector('meta[name="csrf-token"]')?.content ||
    document.querySelector('input[name="csrfmiddlewaretoken"]')?.value;
  if (pageToken && pageToken !== "NOTPROVIDED") return pageToken;
  const cookie = document.cookie
    .split(";")
    .map((value) => value.trim())
    .find((value) => value.startsWith("csrftoken="));
  return cookie ? decodeURIComponent(cookie.slice("csrftoken=".length)) : "";
}

function createMediaViewer(closeLabel) {
  let dialog = document.getElementById("media-viewer");
  if (dialog) return dialog;

  dialog = document.createElement("dialog");
  dialog.id = "media-viewer";
  dialog.className = "ui-media-viewer";
  dialog.setAttribute("aria-labelledby", "media-viewer-title");

  const header = document.createElement("header");
  header.className = "ui-media-viewer-header";
  const title = document.createElement("h2");
  title.id = "media-viewer-title";

  const closeButton = document.createElement("button");
  closeButton.type = "button";
  closeButton.autofocus = true;
  closeButton.className = "ui-media-viewer-close";
  closeButton.setAttribute("aria-label", closeLabel);
  closeButton.textContent = "✕";
  closeButton.addEventListener("click", () => dialog.close());

  const body = document.createElement("div");
  body.dataset.mediaViewerBody = "";
  body.className = "ui-media-viewer-body";
  header.append(title, closeButton);
  dialog.append(header, body);
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  });
  document.body.appendChild(dialog);
  return dialog;
}

function makeMediaOpenButton({ src, kind, title, label }) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "ui-stay-media-open";
  button.dataset.mediaOpen = "";
  button.dataset.mediaSrc = src;
  button.dataset.mediaKind = kind;
  button.dataset.mediaTitle = title;
  button.setAttribute("aria-label", title ? `${label}: ${title}` : label);
  button.setAttribute("aria-haspopup", "dialog");
  return button;
}

function showMedia(opener, { closeLabel, downloadVideoLabel }) {
  const dialog = createMediaViewer(closeLabel);
  const body = dialog.querySelector("[data-media-viewer-body]");
  const isVideo = opener.dataset.mediaKind === "video";
  const title = opener.dataset.mediaTitle || opener.getAttribute("aria-label");
  const preview = document.createElement(isVideo ? "video" : "img");
  const contents = [preview];
  preview.className = "ui-media-viewer-preview";
  if (isVideo) {
    preview.controls = true;
    preview.setAttribute("playsinline", "");
    preview.preload = "metadata";
    const download = document.createElement("a");
    download.className = "ui-media-viewer-download";
    download.href = opener.dataset.mediaSrc;
    download.download = opener.dataset.mediaTitle;
    download.textContent = downloadVideoLabel;
    contents.push(download);
  } else {
    preview.alt = title;
  }
  dialog.querySelector("#media-viewer-title").textContent = title;
  preview.src = opener.dataset.mediaSrc;
  body.replaceChildren(...contents);
  dialog.showModal();
  dialog.querySelector(".ui-media-viewer-close").focus({ preventScroll: true });
  dialog.addEventListener("close", () => {
    if (isVideo) {
      preview.pause();
      preview.removeAttribute("src");
      preview.load();
    }
    for (const node of contents) node.remove();
    if (!dialog.open) opener.focus({ preventScroll: true });
  }, { once: true });
}

function progressReporter(container, filename) {
  const row = document.createElement("div");
  row.className = "mt-2 rounded-lg bg-primary-100";
  const label = document.createElement("div");
  label.className = "px-2 py-1 text-sm text-primary-800 [overflow-wrap:anywhere]";
  label.textContent = filename;
  const track = document.createElement("div");
  track.className = "h-1.5 bg-primary-200";
  const bar = document.createElement("div");
  bar.className = "h-1.5 bg-accent-600 transition-[width]";
  bar.style.width = "0%";
  track.appendChild(bar);
  row.append(label, track);
  container.appendChild(row);

  return {
    complete(percent) {
      bar.style.width = `${percent}%`;
    },
    finish() {
      row.remove();
    },
    fail(message) {
      label.textContent = `${filename}: ${message}`;
      label.classList.replace("text-primary-800", "ui-error");
      bar.classList.replace("bg-accent-600", "bg-red-700");
    },
  };
}

function appendMedia(section, data) {
  const gallery = section.querySelector("[data-media-gallery]");
  gallery.querySelector("[data-media-empty]").hidden = true;

  const figure = document.createElement("figure");
  figure.className = "ui-stay-media-item";
  const isVideo = String(data.content_type || "").startsWith("video");
  const filename = data.filename || "";
  const opener = makeMediaOpenButton({
    src: data.url,
    kind: isVideo ? "video" : "image",
    title: filename,
    label: isVideo ? section.dataset.openVideoLabel : section.dataset.openImageLabel,
  });
  const thumbnail = document.createElement(isVideo ? "span" : "img");
  if (isVideo) {
    thumbnail.className = "ui-stay-media-video";
    thumbnail.setAttribute("aria-hidden", "true");
  } else {
    thumbnail.loading = "lazy";
    thumbnail.alt = "";
    thumbnail.src = data.url;
  }
  opener.append(thumbnail);

  const caption = document.createElement("figcaption");
  caption.className = "ui-stay-media-caption";
  const captionText = document.createElement("span");
  captionText.textContent = filename;

  const deleteButton = document.createElement("button");
  deleteButton.type = "button";
  deleteButton.dataset.deleteUrl = data.delete_url;
  deleteButton.className = "ui-stay-media-delete";
  deleteButton.setAttribute("aria-label", filename ? `${section.dataset.deleteLabel}: ${filename}` : section.dataset.deleteLabel);
  deleteButton.textContent = "✕";
  caption.append(captionText, deleteButton);
  figure.append(opener, caption);
  gallery.prepend(figure);
}

async function uploadFile(section, file) {
  const progress = progressReporter(section.querySelector("[data-media-progress]"), file.name);
  const status = section.querySelector("[data-media-status]");
  status.textContent = "";
  const totalChunks = Math.ceil(file.size / mediaChunkSize) || 1;
  const uploadId = crypto.randomUUID();

  try {
    for (let index = 0; index < totalChunks; index += 1) {
      const start = index * mediaChunkSize;
      const formData = new FormData();
      formData.append("upload_id", uploadId);
      formData.append("chunk_index", String(index));
      formData.append("total_chunks", String(totalChunks));
      formData.append("filename", file.name);
      formData.append("content_type", file.type);
      formData.append("size", String(file.size));
      formData.append("chunk", file.slice(start, Math.min(start + mediaChunkSize, file.size)), file.name);

      const response = await fetch(section.dataset.uploadUrl, {
        method: "POST",
        headers: { "X-CSRFToken": csrfToken() },
        body: formData,
      });
      const data = await response.json();
      if (!response.ok) {
        throw new Error(data.code === "invalid_content" ? data.error : section.dataset.actionError);
      }

      progress.complete(Math.round(((index + 1) / totalChunks) * 100));
      if (data.completed) {
        appendMedia(section, data);
        progress.finish();
        status.textContent = section.dataset.uploadedLabel;
      }
    }
  } catch (error) {
    progress.fail(error.message || section.dataset.actionError);
  }
}

function initializeMediaSection(section) {
  const gallery = section.querySelector("[data-media-gallery]");
  for (const link of gallery.querySelectorAll("a[data-media-open]")) {
    const kind = link.dataset.mediaKind;
    const button = makeMediaOpenButton({
      src: link.getAttribute("href"),
      kind,
      title: link.dataset.mediaTitle,
      label: kind === "video" ? section.dataset.openVideoLabel : section.dataset.openImageLabel,
    });
    button.append(...link.childNodes);
    link.replaceWith(button);
  }

  gallery.addEventListener("click", async (event) => {
    const deleteButton = event.target.closest("[data-delete-url]");
    if (deleteButton) {
      if (!window.confirm(section.dataset.deleteConfirmation)) return;
      deleteButton.disabled = true;
      try {
        const response = await fetch(deleteButton.dataset.deleteUrl, {
          method: "POST",
          headers: { "X-CSRFToken": csrfToken() },
        });
        if (!response.ok) throw new Error(section.dataset.actionError);
        const figure = deleteButton.closest("figure");
        const nextFocus = figure.nextElementSibling?.querySelector("[data-media-open]") ||
          figure.previousElementSibling?.querySelector("[data-media-open]") ||
          section.querySelector("[data-media-input]");
        figure.remove();
        gallery.querySelector("[data-media-empty]").hidden = Boolean(gallery.querySelector("figure"));
        section.querySelector("[data-media-status]").textContent = section.dataset.removedLabel;
        nextFocus?.focus();
      } catch (error) {
        window.alert(error.message || section.dataset.actionError);
      } finally {
        deleteButton.disabled = false;
      }
      return;
    }

    const opener = event.target.closest("button[data-media-open]");
    if (opener) showMedia(opener, section.dataset);
  });

  if (section.dataset.canEdit !== "true") return;
  const dropZone = section.querySelector("[data-media-drop-zone]");
  const input = section.querySelector("[data-media-input]");
  if (!dropZone || !input) return;

  dropZone.addEventListener("dragover", (event) => {
    event.preventDefault();
    dropZone.classList.add("ring-2", "ring-accent-400");
  });
  dropZone.addEventListener("dragleave", () => dropZone.classList.remove("ring-2", "ring-accent-400"));
  dropZone.addEventListener("drop", (event) => {
    event.preventDefault();
    dropZone.classList.remove("ring-2", "ring-accent-400");
    for (const file of event.dataTransfer.files) uploadFile(section, file);
  });
  input.addEventListener("change", () => {
    for (const file of input.files) uploadFile(section, file);
    input.value = "";
  });
}

document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll("[data-stay-media]").forEach(initializeMediaSection);
});
