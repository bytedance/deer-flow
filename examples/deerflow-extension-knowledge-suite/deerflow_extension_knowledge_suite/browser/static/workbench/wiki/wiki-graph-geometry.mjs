/** Deterministic graph geometry. Only positions and viewport transform are synthetic; topology is the scoped DTO. */
export const WIDTH = 620, HEIGHT = 360;
export const clamp = (val, low, high) => Math.max(low, Math.min(high, val));
const STEPS = 34;
// Keep even the initial seeded layout clear of the search and right rail.
const BOUNDS = { left:58, right:WIDTH-108, top:53, bottom:HEIGHT-47 };

export function graphSimulation(nodes, edges, center) {
  const cx = (BOUNDS.left + BOUNDS.right) / 2, cy = (BOUNDS.top + BOUNDS.bottom) / 2;
  const padX = (BOUNDS.right - BOUNDS.left) / 2, padY = (BOUNDS.bottom - BOUNDS.top) / 2;
  const slugs = [...nodes.keys()].sort(), outer = slugs.filter(slug => slug !== center);
  const positions = new Map(outer.map((slug, index) => {
    if (slugs.length === 1) return [slug, { x: cx, y: cy }];
    const angle = -Math.PI / 2 + 2 * Math.PI * index / outer.length;
    const band = outer.length > 32 && index % 2 ? .57 : .91;
    return [slug, { x: cx + Math.cos(angle) * padX * band, y: cy + Math.sin(angle) * padY * band }];
  }));
  if (nodes.has(center)) positions.set(center, { x: cx, y: cy });
  const connected = new Set(edges.flatMap(edge => [edge.source, edge.target]));
  const pinned = new Set();
  let iteration = 0;
  return {
    positions,
    place(slug, x, y) {
      if (!positions.has(slug) || !Number.isFinite(x) || !Number.isFinite(y)) return false;
      pinned.add(slug);
      positions.set(slug, { x, y });
      return true;
    },
    get settled() { return iteration >= STEPS || slugs.length <= 1; },
    step() {
      if (this.settled) return;
      // Linked nodes attract and all nodes repel. Finite damping caps CPU and motion.
      const alpha = 1 - .7 * iteration++ / STEPS;
      const forces = new Map(slugs.map(slug => [slug, { x: 0, y: 0 }]));
      for (let i = 0; i < slugs.length; i++) {
        const key = slugs[i], a = positions.get(key), f = forces.get(key);
        for (let j = i + 1; j < slugs.length; j++) {
          const other = slugs[j], b = positions.get(other), g = forces.get(other);
          const dx = a.x - b.x || .01, dy = a.y - b.y || .01, d2 = Math.max(175, dx * dx + dy * dy);
          const repel = (connected.has(key) && connected.has(other) ? 655 : 330) / d2;
          f.x += dx * repel; f.y += dy * repel; g.x -= dx * repel; g.y -= dy * repel;
        }
      }
      for (const { source, target } of edges) {
        if (source === target) continue;
        const a = positions.get(source), b = positions.get(target), dx = b.x - a.x, dy = b.y - a.y;
        const distance = Math.max(1, Math.hypot(dx, dy));
        const spring = .047 * (distance - 92) / distance;
        const f = forces.get(source), g = forces.get(target);
        f.x += dx * spring; f.y += dy * spring; g.x -= dx * spring; g.y -= dy * spring;
      }
      for (const slug of slugs) {
        if (slug === center || pinned.has(slug)) continue;
        const p = positions.get(slug), f = forces.get(slug);
        p.x = clamp(p.x + alpha * clamp(f.x, -11, 11), BOUNDS.left, BOUNDS.right);
        p.y = clamp(p.y + alpha * clamp(f.y, -11, 11), BOUNDS.top, BOUNDS.bottom);
      }
    },
  };
}

export function pointInViewport(rect, clientX, clientY) {
  const ratio = Math.min(rect.width / WIDTH, rect.height / HEIGHT);
  if (!(ratio > 0) || !Number.isFinite(clientX) || !Number.isFinite(clientY)) return { x: WIDTH / 2, y: HEIGHT / 2 };
  // SVG meet letterboxes the fixed viewBox; exclude that margin before zooming.
  return {
    x: (clientX - rect.left - (rect.width - WIDTH * ratio) / 2) / ratio,
    y: (clientY - rect.top - (rect.height - HEIGHT * ratio) / 2) / ratio,
  };
}

// Inverse of the SVG world translate + scale, after pointInViewport removes the letterbox.
export function pointInGraph(viewportPoint, camera) {
  return { x: (viewportPoint.x - camera.x) / camera.scale, y: (viewportPoint.y - camera.y) / camera.scale };
}

export function zoomCamera(camera, next, pivot = { x: WIDTH / 2, y: HEIGHT / 2 }, at = pivot) {
  const scale = clamp(next, .5, 3);
  const ratio = scale / camera.scale;
  return { scale, x: at.x - (pivot.x - camera.x) * ratio, y: at.y - (pivot.y - camera.y) * ratio };
}

export function fitCamera(positions, hasRightRail = false) {
  if (!positions?.size) return { x: 0, y: 0, scale: 1 };
  const points = [...positions.values()];
  const left = Math.min(...points.map(p => p.x)), right = Math.max(...points.map(p => p.x));
  const top = Math.min(...points.map(p => p.y)), bottom = Math.max(...points.map(p => p.y));
  const inset = hasRightRail ? { left:66, right:130, top:54, bottom:48 } : { left:48, right:48, top:42, bottom:42 };
  const spanX = WIDTH - inset.left - inset.right, spanY = HEIGHT - inset.top - inset.bottom;
  const scale = points.length === 1 ? 1 :
    clamp(Math.min(spanX / Math.max(1, right - left), spanY / Math.max(1, bottom - top)), .5, 1.42);
  return { scale, x: inset.left + (spanX - (left + right) * scale) / 2,
    y: inset.top + (spanY - (top + bottom) * scale) / 2 };
}

// The overlay never infers a group from colors, spacing or missing pages.
// A group is exactly one nontrivial undirected component of the admitted edges.
export function graphComponents(adjacency) {
  const visited = new Set(), components = [];
  for (const slug of adjacency.keys()) {
    if (visited.has(slug)) continue;
    const members = [slug];
    visited.add(slug);
    for (let i = 0; i < members.length; i++) for (const link of adjacency.get(members[i]) ?? []) {
      if (visited.has(link)) continue;
      visited.add(link);
      members.push(link);
    }
    if (members.length >= 3) components.push(members);
  }
  return components;
}

export function graphHull(members, positions, inset = 12) {
  const points = members.map(slug => positions.get(slug)).filter(Boolean).sort((a,b) => a.x - b.x || a.y - b.y);
  const cross = (a,b,c) => (b.x-a.x) * (c.y-a.y) - (b.y-a.y) * (c.x-a.x);
  const half = list => {
    const hull = [];
    for (const p of list) {
      while (hull.length > 1 && cross(hull.at(-2),hull.at(-1),p) <= 0) hull.pop();
      hull.push(p);
    }
    return hull.slice(0,-1);
  };
  const raw = [...half(points), ...half([...points].reverse())];
  if (raw.length < 3) return "";
  const cx = raw.reduce((sum,p) => sum + p.x,0) / raw.length;
  const cy = raw.reduce((sum,p) => sum + p.y,0) / raw.length;
  const hull = raw.map(p => {
    const d = Math.max(1, Math.hypot(p.x-cx,p.y-cy));
    return { x:p.x + inset*(p.x-cx)/d, y:p.y + inset*(p.y-cy)/d };
  });
  const point = p => p.x.toFixed(2)+" "+p.y.toFixed(2);
  const mid = (a,b) => ({ x:(a.x+b.x)/2, y:(a.y+b.y)/2 });
  return "M"+point(mid(hull.at(-1),hull[0]))+hull.map((a,i) => " Q"+point(a)+" "+point(mid(a,hull[(i+1)%hull.length]))).join("")+" Z";
}

export function graphEdgeLine(a, b, sourceRadius, targetRadius) {
  const dx = b.x - a.x, dy = b.y - a.y, length = Math.max(1, Math.hypot(dx, dy));
  const head = Math.min(sourceRadius + 2, length * .32), tail = Math.min(targetRadius + 3, length * .4);
  return { x1: a.x + dx * head / length, y1: a.y + dy * head / length,
    x2: b.x - dx * tail / length, y2: b.y - dy * tail / length };
}
