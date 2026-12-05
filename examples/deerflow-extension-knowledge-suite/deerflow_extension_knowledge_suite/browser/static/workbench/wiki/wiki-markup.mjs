/** Whitelisted DOM rendering: never parse HTML or request images, attachments or resources. */
import { enc } from "../shared/transport.mjs";

export function wikiSlug(value) {
  if (typeof value !== "string" || !value || value.length > 510 || [...value].length > 255) return "";
  const parts = value.split("/");
  return parts.length <= 20 && parts.every(part => part !== "." && part !== ".." && /^[\p{L}\p{N}_.-]+$/u.test(part))
    ? parts.map(enc).join("/") : "";
}

function publicUrl(raw) {
  if (typeof raw !== "string" || !/^https?:\/\//i.test(raw) || /[\u0000-\u001f\u007f\\]/.test(raw)) return "";
  try {
    const url = new URL(raw);
    const host = globalThis.window?.location?.hostname?.toLowerCase().replace(/\.$/, "");
    const target = url.hostname.toLowerCase().replace(/\.$/, "");
    // Referrer policy alone cannot prevent same-host cookie delivery on a navigation.
    if (host && (target === host || target.endsWith("." + host) || host.endsWith("." + target))) return "";
    if ((url.protocol === "https:" || url.protocol === "http:") && !url.username && !url.password) return url.href;
  } catch { /* Never activate a URL that did not parse. */ }
  return "";
}

const MATH_NS = "http://www.w3.org/1998/Math/MathML";
const MATH_SYMBOLS = new Map(Object.entries({
  alpha:"α", beta:"β", gamma:"γ", delta:"δ", epsilon:"ε", theta:"θ", lambda:"λ", mu:"μ", pi:"π", rho:"ρ",
  sigma:"σ", tau:"τ", phi:"φ", omega:"ω", Gamma:"Γ", Delta:"Δ", Theta:"Θ", Lambda:"Λ", Pi:"Π", Sigma:"Σ", Phi:"Φ", Omega:"Ω",
  neq:"≠", ne:"≠", le:"≤", leq:"≤", ge:"≥", geq:"≥", approx:"≈", equiv:"≡", in:"∈", notin:"∉", subset:"⊂",
  times:"×", cdot:"⋅", div:"÷", pm:"±", mp:"∓", sum:"∑", prod:"∏", int:"∫", infty:"∞", partial:"∂", nabla:"∇",
  to:"→", rightarrow:"→", leftarrow:"←", implies:"⇒", ldots:"…", cdots:"⋯", dots:"…",
  vert:"|", Vert:"‖", "|":"‖", "{":"{", "}":"}", "%":"%", "$":"$", lVert:"‖", rVert:"‖", lvert:"|", rvert:"|",
  langle:"⟨", rangle:"⟩", lceil:"⌈", rceil:"⌉", lfloor:"⌊", rfloor:"⌋",
}));
const FUNCTIONS = new Set(["sin","cos","tan","log","ln","lim","min","max","det","rank","ker","sup","inf","exp"]);
const MATH_MATRICES = new Map([["matrix",["",""]],["pmatrix",["(",")"]],["bmatrix",["[","]"]],["Bmatrix",["{","}"]],["vmatrix",["|","|"]],["Vmatrix",["‖","‖"]]]);

// Small bounded TeX subset for the browser's native MathML. Every emitted
// tag/attribute is fixed; unknown commands keep the entire source literal.
function mathNode(el, raw, display = false) {
  const literal = () => el(display ? "pre" : "code", raw, {class:"kb-wiki-math-fallback"});
  const tex = (raw.startsWith("$$") || raw.startsWith("\\[") || raw.startsWith("\\(") ? raw.slice(2,-2) : raw.slice(1,-1)).trim();
  if (!tex || tex.length>1000 || typeof document.createElementNS!=="function") return literal();
  function element(tag,content) {
    const node=document.createElementNS(MATH_NS,tag);
    if (typeof content==="string") node.textContent=content;
    else if (Array.isArray(content)) node.append(...content);
    else if (content) node.append(content);
    return node;
  }
  const tokens=tex.match(/\\[A-Za-z]+|\\[^\r\n]|(?:\d+(?:\.\d+)?)|[^\s]|\s+/gu) ?? [];
  if (tokens.length>320) return literal();
  let i=0;
  const peek=()=>{ while (tokens[i]?.trim()==="") i++; return tokens[i]; };
  function take(value) {
    if (peek()!==value) throw new Error("Unsupported formula");
    i++;
  }
  function commandName() {
    take("{");
    let name="";
    while (peek() && peek()!=="}") {
      if (!/^[\p{L}\d .,+-]$/u.test(tokens[i])) throw new Error("Unsupported formula argument");
      name+=tokens[i++];
    }
    take("}");
    return name;
  }
  function matrix(name,depth) {
    if (!MATH_MATRICES.has(name)) throw new Error("Unsupported formula matrix");
    const rows=[];
    let cells=[], columns;
    for (;;) {
      cells.push(element("mtd",sequence(depth+1,new Set(["&","\\\\","\\end"]))));
      if (cells.length>12 || rows.length>12) throw new Error("Formula matrix too large");
      if (peek()==="&") { i++; continue; }
      if (columns!==undefined && cells.length!==columns) throw new Error("Uneven formula matrix");
      columns=cells.length;
      rows.push(element("mtr",cells));
      cells=[];
      if (peek()==="\\end") { i++; if (commandName()!==name) throw new Error("Invalid formula matrix"); break; }
      take("\\\\");
    }
    const table=element("mtable",rows);
    const [open,close]=MATH_MATRICES.get(name);
    return open ? element("mrow",[element("mo",open),table,element("mo",close)]) : table;
  }
  function atom(depth) {
    if (depth>15) throw new Error("Formula nesting too deep");
    const token=peek();
    if (!token || ["}","^","_","&"].includes(token)) throw new Error("Invalid formula atom");
    i++;
    if (token==="{") { const group=sequence(depth+1,new Set(["}"])); take("}"); return group; }
    if (token==="\\frac") return element("mfrac",[atom(depth+1),atom(depth+1)]);
    if (token==="\\sqrt") return element("msqrt",[atom(depth+1)]);
    if (token==="\\begin") return matrix(commandName(),depth+1);
    if (token==="\\operatorname" || token==="\\text") {
      // There is no HTML interpretation inside text arguments.
      take("{");
      let text="";
      while (tokens[i] && tokens[i]!=="}") {
        if (tokens[i]==="{" || tokens[i].startsWith("\\")) throw new Error("Unsupported formula text");
        text+=tokens[i++];
      }
      take("}");
      const node=element(token==="\\text"?"mtext":"mi",text);
      if (token!=="\\text") node.setAttribute("mathvariant","normal");
      return node;
    }
    if (token==="\\mathbf" || token==="\\mathrm" || token==="\\mathit" || token==="\\mathbb" || token==="\\mathcal") {
      const style=element("mstyle",[atom(depth+1)]);
      style.setAttribute("mathvariant",({ "\\mathbf":"bold", "\\mathrm":"normal", "\\mathit":"italic", "\\mathbb":"double-struck", "\\mathcal":"script" })[token]);
      return style;
    }
    if (token==="\\left" || token==="\\right") {
      if (peek()===".") { i++; return element("mrow"); }
      return atom(depth+1);
    }
    if (token.startsWith("\\")) {
      const key=token.slice(1);
      if (/^(?:,|;|:|!| |quad|qquad)$/.test(key)) {
        const node=element("mspace"); node.setAttribute("width", key==="qquad"?"2em":key==="quad"?"1em":"0.2em"); return node;
      }
      if (FUNCTIONS.has(key)) {
        const fn=element("mi",key); fn.setAttribute("mathvariant","normal"); return fn;
      }
      if (!MATH_SYMBOLS.has(key)) throw new Error("Unknown formula command");
      const symbol=MATH_SYMBOLS.get(key);
      return element(/^\p{L}$/u.test(symbol)?"mi":"mo",symbol);
    }
    if (!/^[\p{L}\p{N}+\-*=<>?!|.,:;()\[\]/′∥≤≥≠∞×⋅∑∫]+$/u.test(token))
      throw new Error("Unsupported formula characters");
    return element(/^\d/.test(token)?"mn":/^\p{L}$/u.test(token)?"mi":"mo",token);
  }
  function sequence(depth,stop=new Set()) {
    const nodes=[];
    while (peek() && !stop.has(peek())) {
      const base=atom(depth);
      let sup,sub;
      while (["^","_"].includes(peek())) {
        const marker=tokens[i++];
        if (marker==="^" && !sup) sup=atom(depth+1);
        else if (marker==="_" && !sub) sub=atom(depth+1);
        else throw new Error("Repeated formula script");
      }
      nodes.push(sub&&sup ? element("msubsup",[base,sub,sup]) :
        sub ? element("msub",[base,sub]) : sup ? element("msup",[base,sup]) : base);
    }
    return element("mrow",nodes);
  }
  try {
    const root=element("math",[sequence(0)]);
    if (i!==tokens.length) return literal();
    root.setAttribute("class","kb-wiki-math");
    root.setAttribute("display",display?"block":"inline");
    if (!display) return root;
    const frame=el("div","",{class:"kb-wiki-formula-block"});
    frame.append(root);
    return frame;
  } catch { return literal(); }
}

const inlinePattern = /(?<code>(?<!`)`[^`\n]{1,500}`)|(?<math>\\\([^\n]{1,1000}?\\\)|(?<![\\$])\$(?![\s$])[^\n$]{1,1000}?(?<![\\\s])\$(?![\d$]))|(?<link>!?\[(?<label>[^\]\n]{1,300})\]\((?<target>[^\n)]{1,1000})\))|\[\[(?<wiki>[^\]\n]{1,300})\]\]|\*\*(?<strong>[^*\n]{1,500})\*\*|\*(?<em>[^*\n]{1,500})\*/g;

function leadingTitle(value,title) {
  if (typeof title!=="string" || !title.trim()) return value;
  const initial=/^(?:\s*\r?\n)*#\s+([^\r\n]+)\r?\n*/.exec(value);
  if (initial && initial[1].trim().toLowerCase()===title.trim().toLowerCase()) return value.slice(initial[0].length);
  return value;
}

export function wikiMarkdown(u, value, visit, {title, linkTitle} = {}) {
  const { el, t, button } = u;
  const article = el("div", "", { class: "kb-wiki-markdown" });
  if (typeof value !== "string") return article;

  function inline(parent,line) {
    let cursor=0;
    for (const match of line.matchAll(inlinePattern)) {
      if (match.index>cursor) parent.append(el("span",line.slice(cursor,match.index)));
      const {code,math,link,label,target,wiki,strong,em}=match.groups;
      if (code) parent.append(el("code",code.slice(1,-1)));
      else if (math) parent.append(mathNode(el,math));
      else if (strong) parent.append(el("strong",strong));
      else if (em) parent.append(el("em",em));
      else if (link?.startsWith("!")) parent.append(el("span",t("[Image not shown] ","[未显示图片] ")+label));
      else if (wiki) {
        const [slug,alias]=wiki.split("|",2).map(part=>part.trim());
        const label=alias || linkTitle?.(slug) || slug.split("/").at(-1) || slug;
        if (wikiSlug(slug) && visit) parent.append(button(label,()=>visit(slug),{class:"kb-content-inline-link kb-wiki-inline-link"}));
        else parent.append(el("span",label));
      } else {
        const href=publicUrl(target);
        if (href) parent.append(el("a",label,{href,target:"_blank",rel:"noopener noreferrer",referrerpolicy:"no-referrer"}));
        else if (wikiSlug(target) && visit) parent.append(button(label,()=>visit(target),{class:"kb-content-inline-link kb-wiki-inline-link"}));
        else parent.append(el("span",label || link));
      }
      cursor=match.index+match[0].length;
    }
    if (cursor<line.length) parent.append(el("span",line.slice(cursor)));
  }

  let fence=null, lists=[], mathBlock=null;
  for (const line of leadingTitle(value.slice(0,200000),title).split(/\r?\n/).slice(0,10000)) {
    if (mathBlock) {
      mathBlock.lines.push(line);
      if (line.trim().endsWith(mathBlock.close)) {
        article.append(mathNode(el,mathBlock.lines.join("\n").trim(),true));
        mathBlock=null;
      }
      continue;
    }
    if (/^\s*`{3,}/.test(line)) {
      if (fence) { article.append(el("pre",fence.join("\n"),{class:"kb-plain-text"})); fence=null; }
      else fence=[];
      lists=[];
      continue;
    }
    if (fence) { fence.push(line); continue; }
    const trimmed=line.trim();
    if (!trimmed) continue;
    if (trimmed.startsWith("$$") || trimmed.startsWith("\\[")) {
      lists=[];
      const close=trimmed.startsWith("$$")?"$$":"\\]";
      if (trimmed.length>3 && trimmed.endsWith(close)) article.append(mathNode(el,trimmed,true));
      else mathBlock={lines:[trimmed],close};
      continue;
    }
    const bullet=/^(\s*)(?:([-+*])|(\d{1,6})\.)\s+(.+)$/.exec(line);
    if (bullet) {
      const indent=bullet[1].replaceAll("\t","    ").length;
      const tag=bullet[3]?"ol":"ul";
      while (lists.length && lists.at(-1).indent>indent) lists.pop();
      const current=lists.at(-1);
      if (!current || (current.indent<indent && lists.length<12) || (current.indent===indent && current.tag!==tag)) {
        if (current?.indent===indent) lists.pop();
        const node=el(tag,"",bullet[3] && bullet[3]!=="1"?{start:bullet[3]}:{});
        (lists.at(-1)?.last ?? article).append(node);
        lists.push({tag,indent,node,last:null});
      }
      const item=el("li");
      inline(item,bullet[4]);
      lists.at(-1).node.append(item);
      lists.at(-1).last=item;
      continue;
    }
    lists=[];
    const heading=/^\s*(#{1,6})\s+(.+)$/.exec(line);
    const quote=/^>\s?(.*)$/.exec(line);
    const block=el(heading ? "h"+Math.min(6,heading[1].length+3) : quote ? "blockquote" : "p");
    inline(block,heading?.[2] ?? quote?.[1] ?? line);
    article.append(block);
  }
  if (fence) article.append(el("pre",fence.join("\n"),{class:"kb-plain-text"}));
  if (mathBlock) article.append(el("pre",mathBlock.lines.join("\n"),{class:"kb-wiki-math-fallback"}));
  return article;
}
