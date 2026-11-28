(function (root) {
  "use strict";

  const MAX_FILE_BYTES = 1_000_000;
  const MAX_LINK_BYTES = 12_000;

  function bytes(document) {
    if (!document || typeof document !== "object" || document.version !== 1) {
      throw new TypeError("Serve un documento JSON versione 1.");
    }
    return new TextEncoder().encode(JSON.stringify(document));
  }

  function link(document, { rendition = false } = {}) {
    const data = bytes(document);
    if (data.length > MAX_LINK_BYTES) return null;

    let binary = "";
    for (const byte of data) binary += String.fromCharCode(byte);
    const payload = btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
    return `pontetermico://stampa?${rendition ? "r" : "d"}=${payload}`;
  }

  function download(document, { rendition = false, name = "Stampa" } = {}) {
    const data = bytes(document);
    if (data.length > MAX_FILE_BYTES) {
      throw new RangeError("Il file supera 1 MB. Dividi il documento in più stampe.");
    }
    const blobURL = URL.createObjectURL(new Blob([data], { type: "application/octet-stream" }));
    const element = window.document.createElement("a");
    const safeName = String(name).replace(/[^A-Za-z0-9_-]/g, "_").slice(0, 100) || "Stampa";
    element.href = blobURL;
    element.download = safeName + (rendition ? ".rendiconto" : ".stampa58");
    window.document.body.append(element);
    element.click();
    element.remove();
    setTimeout(() => URL.revokeObjectURL(blobURL), 30_000);
  }

  root.PonteTermico = Object.freeze({ link, download, MAX_FILE_BYTES, MAX_LINK_BYTES });
})(globalThis);
