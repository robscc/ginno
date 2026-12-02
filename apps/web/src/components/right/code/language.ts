/**
 * Extension → Monaco language id for the code panel viewer (design §4.5:
 * "语言按扩展名映射到 Monaco 内置 basic-languages，未知扩展名退 plaintext +
 * 自动换行").
 *
 * Ids are the built-in `monaco-editor/esm/vs/basic-languages` ids, so we never
 * need to register a language ourselves. The runtime's `/api/code/read` response
 * already carries a `language` field; this module is the client-side fallback
 * (and the authoritative list for what the viewer *can* highlight).
 */

/** Extensions (lower-case, no dot) → Monaco basic-language id. */
const LANGUAGE_BY_EXT: Record<string, string> = {
  // JavaScript / TypeScript
  js: "javascript",
  mjs: "javascript",
  cjs: "javascript",
  jsx: "javascript",
  ts: "typescript",
  mts: "typescript",
  cts: "typescript",
  tsx: "typescript",
  // Data / config
  json: "json",
  jsonc: "json",
  json5: "json",
  geojson: "json",
  yml: "yaml",
  yaml: "yaml",
  toml: "ini",
  ini: "ini",
  cfg: "ini",
  conf: "ini",
  properties: "ini",
  env: "ini",
  csv: "plaintext",
  tsv: "plaintext",
  // Markup / styles
  html: "html",
  htm: "html",
  vue: "html",
  svelte: "html",
  xml: "xml",
  svg: "xml",
  xsl: "xml",
  plist: "xml",
  css: "css",
  scss: "scss",
  sass: "scss",
  less: "less",
  md: "markdown",
  markdown: "markdown",
  mdx: "markdown",
  // Systems / compiled
  c: "c",
  h: "c",
  cpp: "cpp",
  cxx: "cpp",
  cc: "cpp",
  hpp: "cpp",
  hh: "cpp",
  hxx: "cpp",
  cs: "csharp",
  java: "java",
  go: "go",
  rs: "rust",
  swift: "swift",
  kt: "kotlin",
  kts: "kotlin",
  scala: "scala",
  dart: "dart",
  lua: "lua",
  r: "r",
  // Scripting / shells
  py: "python",
  pyi: "python",
  rb: "ruby",
  php: "php",
  pl: "perl",
  pm: "perl",
  sh: "shell",
  bash: "shell",
  zsh: "shell",
  fish: "shell",
  ps1: "powershell",
  psm1: "powershell",
  bat: "bat",
  cmd: "bat",
  // Query / schema / infra
  sql: "sql",
  psql: "pgsql",
  mysql: "mysql",
  graphql: "graphql",
  gql: "graphql",
  proto: "protobuf",
  tf: "hcl",
  hcl: "hcl",
  // Misc
  ex: "elixir",
  exs: "elixir",
  clj: "clojure",
  cljs: "clojure",
  fs: "fsharp",
  vb: "vb",
  sol: "solidity",
  diff: "plaintext",
  patch: "plaintext",
  log: "plaintext",
  txt: "plaintext",
};

/** Whole-filename matches (no extension, or an extension we must not trust). */
const LANGUAGE_BY_NAME: Record<string, string> = {
  dockerfile: "dockerfile",
  ".dockerignore": "plaintext",
  ".gitignore": "plaintext",
  ".gitattributes": "plaintext",
  ".npmrc": "ini",
  ".editorconfig": "ini",
  ".env": "ini",
  ".bashrc": "shell",
  ".zshrc": "shell",
  ".profile": "shell",
  gemfile: "ruby",
  rakefile: "ruby",
};

export const PLAINTEXT = "plaintext";

/**
 * Resolve a Monaco language id from a path.
 *
 * Unknown extensions and extension-less files (Makefile, LICENSE, …) fall back
 * to `plaintext`, which the viewer opens with soft wrap on — see
 * `MonacoEditor`'s `wordWrap: "on"` default (design §4.5).
 */
export function languageForPath(path: string): string {
  const name = path.split("/").pop() ?? path;
  const lower = name.toLowerCase();

  const byName = LANGUAGE_BY_NAME[lower];
  if (byName) return byName;

  const dot = lower.lastIndexOf(".");
  if (dot <= 0) return PLAINTEXT; // no extension, or a dotfile (".env" handled above)
  const ext = lower.slice(dot + 1);
  return LANGUAGE_BY_EXT[ext] ?? PLAINTEXT;
}

/** Client-side image set. Mirrors the runtime's `files.extractors.IMAGE_EXTS`
 * (svg deliberately absent here too: language.ts maps it to xml, so it is a
 * text preview, not an ImagePreview case) plus formats the runtime doesn't
 * classify but Preview/Photos handle (heic/tiff/avif/ico). */
const IMAGE_EXTS = new Set([
  "png", "jpg", "jpeg", "gif", "webp", "bmp",
  "heic", "tiff", "tif", "avif", "ico",
]);

/**
 * True when a file has NO in-panel preview worth a click: the extension is
 * neither in the Monaco language tables (code/text → editor) nor a playable
 * media type (image or MP4). pdf/docx/xlsx/pptx/zip/dmg/… land here — the tree
 * shows them a hover button to open with the OS default app instead (the
 * right-click menu item exists, but hover avoids the dig). Files without an
 * extension (Makefile, LICENSE) and dotfiles stay text previews → false.
 */
export function isExternalOnlyFile(path: string): boolean {
  const name = path.split("/").pop() ?? path;
  const lower = name.toLowerCase();
  if (LANGUAGE_BY_NAME[lower]) return false;
  const dot = lower.lastIndexOf(".");
  if (dot <= 0) return false;
  const ext = lower.slice(dot + 1);
  return !LANGUAGE_BY_EXT[ext] && !IMAGE_EXTS.has(ext) && ext !== "mp4";
}

/**
 * Files whose rendered form is a standalone web PAGE: the code panel offers a
 * Preview (sandboxed iframe) mode for them in addition to source view. Deliberately
 * html/htm only — vue/svelte map to the html *language* for highlighting but are
 * not renderable documents, and svg stays an inert ImagePreview case.
 */
export function isRenderableHtml(path: string): boolean {
  const name = (path.split("/").pop() ?? path).toLowerCase();
  return name.endsWith(".html") || name.endsWith(".htm");
}