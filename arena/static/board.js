// Coordinates are always intersections, in referee order from the top left.
class Board {
  constructor(svg, prefix = "") {
    this.svg = svg;
    this.label = svg.getAttribute("aria-label");
    this.marker = svg.querySelector(".last-mark");
    this.lines = svg.querySelector(".winning-line");
    this.grid = svg.querySelector(".intersections");
    this.pieces = [...svg.querySelectorAll(".piece")];
    this.points = this.pieces.map(piece => {
      const {e, f} = piece.transform.baseVal.getItem(0).matrix;
      return [e, f];
    });
    this.count = this.points.length;
    this.prefix = prefix;
    if (!prefix) return;
    // Clones must not reference paint servers belonging to a removed card.
    for (const node of svg.querySelectorAll("defs [id]")) node.id = prefix + node.id;
    for (const node of svg.querySelectorAll("defs [fill]")) {
      node.setAttribute("fill", node.getAttribute("fill").replace("url(#", "url(#" + prefix));
    }
  }

  reset(points) {
    this.grid.replaceChildren();
    this.points = points;
    this.count = 0;
  }

  show(count, won, status) {
    // Broadcasts append stones. Numbered diagrams can seek in both directions.
    if (this.grid) {
      for (let i = this.count; i < count; i++) {
        const stone = document.createElementNS(this.svg.namespaceURI, "use");
        stone.setAttribute("href", "#" + this.prefix + (i % 2 ? "white" : "black"));
        stone.setAttribute("x", this.points[i][0]);
        stone.setAttribute("y", this.points[i][1]);
        this.grid.append(stone);
      }
    } else {
      for (let i = Math.min(this.count, count); i < Math.max(this.count, count); i++) {
        this.pieces[i].toggleAttribute("hidden", i >= count);
      }
      this.svg.setAttribute("aria-label", this.label + (status ? " · " + status : ""));
    }
    this.count = count;
    this.marker.toggleAttribute("hidden", !count || status === "");
    if (count) {
      this.marker.setAttribute("cx", this.points[count - 1][0]);
      this.marker.setAttribute("cy", this.points[count - 1][1]);
    }
    if (this.lines.childElementCount) this.lines.replaceChildren();
    if (won && count) this.markLines();
  }

  markLines() {
    const [x, y] = this.points.at(-1);
    const own = new Set(this.points.filter((_, i) => (this.count - i) % 2).map(String));
    // Mark overlines and simultaneous wins, keeping the numbered centers clear.
    for (const [dx, dy] of [[1, 0], [0, 1], [1, 1], [1, -1]]) {
      let a = 0, b = 0;
      const point = i => [x + i * dx, y + i * dy];
      while (own.has(String(point(a - 1)))) a--;
      while (own.has(String(point(b + 1)))) b++;
      if (b - a < 4) continue;
      const line = document.createElementNS(this.svg.namespaceURI, "line");
      line.setAttribute("x1", point(a)[0]);
      line.setAttribute("y1", point(a)[1]);
      line.setAttribute("x2", point(b)[0]);
      line.setAttribute("y2", point(b)[1]);
      line.setAttribute("pathLength", b - a);
      this.lines.append(line);
    }
  }
}
