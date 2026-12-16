import { installWorkerXml } from "./worker-xml.js";
import { prepareWordOutline } from "./search.js";
import { resolvePartPath, checkModelBudget } from "./document-model.js";

/** Strip parser/ZIP instances and parent links; the renderer reconstructs parents. */
function plainModel(value, seen = new Map()) {
  if (!value || typeof value !== "object") return value;
  if (seen.has(value)) return seen.get(value);
  const result = Array.isArray(value) ? [] : Object.create(null);
  seen.set(value, result);
  for (const [key, child] of Object.entries(value)) {
    if (key.startsWith("_") || key === "parent") continue;
    if (typeof child === "function" || child?.nodeType)
      throw new Error("Unsupported Word model value");
    result[key] = plainModel(child, seen);
  }
  return result;
}

export async function prepareWord(zip) {
  installWorkerXml();
  const headings = await prepareWordOutline(zip);
  const { parseAsync } = await import("docx-preview");
  const document = await parseAsync(
    await zip.generateAsync({ type: "arraybuffer", compression: "STORE" }),
    {
      ignoreFonts: true,
      renderAltChunks: false,
      useBase64URL: false,
    },
  );
  const selected = { rels: document.rels, partsMap: document.partsMap };
  for (const [name, part] of Object.entries(document))
    if (name.endsWith("Part")) selected[name] = part;
  const word = plainModel(selected);
  const images = {};
  for (const part of document.parts)
    for (const rel of part.rels ?? []) {
      if (!rel.type.endsWith("/image") || rel.targetMode === "External")
        continue;
      const path = resolvePartPath(part.path, rel.target);
      const entry = zip.file(path);
      if (entry && !Object.hasOwn(images, path))
        images[path] = await entry.async("uint8array");
    }
  const result = { kind: "docx", word, headings, images };
  checkModelBudget(result);
  return result;
}

