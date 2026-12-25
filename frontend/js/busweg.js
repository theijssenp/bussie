// ============================================================
// Bussie — Het wegdek onder de bussen
// Maakt van alle busroutes samen één wegennet: waar twintig lijnen
// dezelfde straat volgen ligt maar één weg, met één middenstreep.
// ============================================================

const CEL = 1024;          // m, per vak rekenen we het wegennet één keer uit
const STAP = 8;            // m tussen twee monsters langs een route
const SAMEN = 7;           // m: dichter bij elkaar is het dezelfde weg
const EVENWIJDIG = 0.85;   // cosinus; schuiner is het een kruising of afslag
const MIN_STREEP = 28;     // m: op kortere stukjes geen middenstreep
const BUDGET = 8;          // ms rekenwerk per tekenbeurt

/**
 * Treinen, veerboten en de metro liggen niet op straat. Het bundelformaat
 * draagt geen vervoerssoort, maar aan naam en nummer is die te zien:
 * treinen heten "A <-> B", veerboten F1, F2, …
 */
export function rijdtOpWeg(r) {
  const naam = r.naam || '', lijn = r.lijn || '';
  if (/^stopbus/i.test(lijn)) return true;
  if (naam.includes('<->')) return false;
  if (/^(F\d+|MS\d+|M\d{2}|TESO|Veerdienst|Sneldienst)$/i.test(lijn)) return false;
  if (/^Lijn 5[0-4]$/.test(naam)) return false;   // Amsterdamse metro
  return true;
}

export class BusWegen {
  constructor(lijnen) {
    this.vakken = new Map();   // "cx,cy" → { weg, streep } in wereldmeters
    // Lange routes eerst: die leveren de langste doorlopende stukken op
    this.routes = lijnen
      .filter(r => r._opWeg && r._segmenten)
      .sort((a, b) => b.pts.length - a.pts.length);
  }

  /**
   * De vakken die dit beeld raakt. Er wordt per beurt maar kort gerekend;
   * `compleet` zegt of er nog vakken ontbreken.
   */
  zichtbaar(b) {
    const uit = [];
    const begin = performance.now();
    let compleet = true;
    const x1 = Math.floor(b.maxX / CEL), y1 = Math.floor(b.maxY / CEL);
    for (let cx = Math.floor(b.minX / CEL); cx <= x1; cx++) {
      for (let cy = Math.floor(b.minY / CEL); cy <= y1; cy++) {
        const sleutel = `${cx},${cy}`;
        let vak = this.vakken.get(sleutel);
        if (!vak) {
          if (performance.now() - begin > BUDGET) { compleet = false; continue; }
          vak = this._bouw(cx * CEL, cy * CEL);
          this.vakken.set(sleutel, vak);
        }
        if (vak.weg.length) uit.push(vak);
      }
    }
    return { vakken: uit, compleet };
  }

  _bouw(x0, y0) {
    const x1 = x0 + CEL, y1 = y0 + CEL;
    const raster = new Map();   // rastervak van SAMEN meter → monsters
    const weg = [], streep = [];
    let stukNr = 0;

    const bezet = (x, y, ux, uy, stuk) => {
      const gx = Math.floor(x / SAMEN), gy = Math.floor(y / SAMEN);
      for (let i = gx - 1; i <= gx + 1; i++) {
        for (let j = gy - 1; j <= gy + 1; j++) {
          const lijst = raster.get(i * 1e6 + j);
          if (!lijst) continue;
          for (const m of lijst) {
            if (m.stuk === stuk) continue;
            if (Math.abs(m.ux * ux + m.uy * uy) < EVENWIJDIG) continue;
            if (Math.hypot(m.x - x, m.y - y) < SAMEN) return true;
          }
        }
      }
      return false;
    };

    for (const r of this.routes) {
      for (const seg of r._segmenten) {
        const b = seg.b;
        if (b.maxX < x0 || b.minX > x1 || b.maxY < y0 || b.minY > y1) continue;
        const pts = seg.pts;
        let stuk = null, nr = 0, lengte = 0;
        const sluit = () => {
          if (stuk && stuk.length >= 4) {
            weg.push(stuk);
            if (lengte >= MIN_STREEP) streep.push(stuk);
          }
          stuk = null;
          lengte = 0;
        };

        for (let i = 1; i < pts.length; i++) {
          const ax = pts[i - 1][0], ay = pts[i - 1][1];
          const dx = pts[i][0] - ax, dy = pts[i][1] - ay;
          if (Math.max(ax, ax + dx) < x0 || Math.min(ax, ax + dx) > x1 ||
              Math.max(ay, ay + dy) < y0 || Math.min(ay, ay + dy) > y1) { sluit(); continue; }
          const len = Math.hypot(dx, dy);
          if (len === 0) continue;
          const ux = dx / len, uy = dy / len;
          const n = Math.ceil(len / STAP);
          for (let k = 0; k < n; k++) {
            const mx = ax + dx * (k + 0.5) / n, my = ay + dy * (k + 0.5) / n;
            const buiten = mx < x0 || mx >= x1 || my < y0 || my >= y1;
            if (buiten || bezet(mx, my, ux, uy, stuk ? nr : -1)) { sluit(); continue; }
            if (!stuk) {
              nr = ++stukNr;
              stuk = [ax + dx * k / n, ay + dy * k / n];
            }
            // Op een recht stuk volstaat het eindpunt; tussenpunten
            // verlengen de vorige stap
            if (k > 0 && stuk.recht === i) { stuk.length -= 2; }
            stuk.push(ax + dx * (k + 1) / n, ay + dy * (k + 1) / n);
            stuk.recht = i;
            lengte += len / n;
            const sleutel = Math.floor(mx / SAMEN) * 1e6 + Math.floor(my / SAMEN);
            const m = { x: mx, y: my, ux, uy, stuk: nr };
            const lijst = raster.get(sleutel);
            if (lijst) lijst.push(m);
            else raster.set(sleutel, [m]);
          }
        }
        sluit();
      }
    }
    return { weg, streep };
  }
}
