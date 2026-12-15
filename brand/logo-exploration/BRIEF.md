# Lemon — Standalone Brand Mark & Motion Direction Brief

**Brand:** Lemon — Calm D2C Tax, Books & Compliance OS  
**Deliverable Type:** Standalone symbol marks (zero embedded text) engineered for Apple / Meta / Astryx Neutral surfaces and GPU-only web motion (`transform`, `opacity`, `stroke-dashoffset`).  
**Interactive Studio:** [index.html](file:///c:/Users/yashu/OneDrive/Desktop/Lemon/brand/logo-exploration/index.html)  
**Motion Tokens:** [motion-tokens.css](file:///c:/Users/yashu/OneDrive/Desktop/Lemon/brand/logo-exploration/svg/motion-tokens.css)

---

## 1. The Four Minimalist Concepts

### 01 — Citrus Seal (*Quiet Heritage*)
- **Geometry:** Tilted `-42°` vesica piscis split cleanly across its diagonal axis into symmetrical counter-balanced crescents framing a sleek lenticular core (`64×64` viewBox).
- **Narrative:** Visualizes double-entry balance (`Dr == Cr`) with Swiss precision — calm, understated, and instantly recognizable at `16px` favicon scale.
- **Light Tokens:** Crescents `#0A1317` (Astryx primary ink) · Core gradient `#E5B53B` → `#C69214`.
- **Dark Tokens:** Crescents `#EEF1F4` · Core gradient `#F8D25A` → `#D9A41E`.
- **Vector Assets:** `svg/01-citrus-seal.svg`, `svg/01-citrus-seal-dark.svg`, `svg/01-citrus-seal-mono.svg`.
- **Concept Render:** `concepts/01-citrus-seal.png`.

### 02 — Botanical Aperture (*Botanical Reserve*)
- **Geometry:** Precision `r=26.2` outer rind ring enclosing six radial rounded citrus segments around a `r=3.4` center jewel, with the upper-right `-30°` segment elevated in gold.
- **Narrative:** Unites a citrus cross-section, precision camera aperture, and financial pie chart — heritage trust grounded by a clear highlight of insight.
- **Light Tokens:** Ring & 5 segments `#0E3B2C` · Hero segment & jewel `#DFBA42` → `#B8901D` / `#C9A227`.
- **Dark Tokens:** Ring & 5 segments `#2D8B68` · Hero segment & jewel `#F7DA6A` → `#E2B935` / `#F0CE59`.
- **Vector Assets:** `svg/02-botanical-aperture.svg`, `svg/02-botanical-aperture-dark.svg`, `svg/02-botanical-aperture-mono.svg`.
- **Concept Render:** `concepts/02-botanical-aperture.png`.

### 03 — Monolith Ribbon (*Editorial Monochrome*)
- **Geometry:** Paired golden-ratio (`1.60`) continuous stroke loops offset along the `-45°` axis, interlocking around a crisp central ochre lens (`pathLength="100"` baked in for stroke animations).
- **Narrative:** Meta/Apple sculptural ribbon geometry symbolizing automated reconciliation across Shopify, Bank statements, and GST filings locking seamlessly into clarity.
- **Light Tokens:** Ribbon gradients `#0A1317` → `#374654` · Center lens `#EAB82E` → `#D69804`.
- **Dark Tokens:** Ribbon gradients `#F2F4F6` → `#9AA5B1` · Center lens `#F9D45C` → `#D9A414`.
- **Vector Assets:** `svg/03-monolith-ribbon.svg`, `svg/03-monolith-ribbon-dark.svg`, `svg/03-monolith-ribbon-mono.svg`.
- **Concept Render:** `concepts/03-monolith-ribbon.png`.

### 04 — The Quiet Citrus (*Sculpted Citrus Gold*)
- **Geometry:** Minimalist `-38°` sculpted citrus body pierced by a true transparent SVG `<mask>` shoulder glint, paired with one poised teardrop leaf separated by clear breathing space.
- **Narrative:** Pure pictorial warmth — unmistakable as "Lemon" from `16px` browser tab up to `240px` marketing hero while keeping Astryx's calm editorial restraint.
- **Light Tokens:** Citrus gradient `#F0BE2E` → `#D19406` → `#A86F00` · Leaf `#0A1317`.
- **Dark Tokens:** Citrus gradient `#F9D45C` → `#DFAA1B` · Leaf `#F2F4F6`.
- **Vector Assets:** `svg/04-quiet-citrus.svg`, `svg/04-quiet-citrus-dark.svg`, `svg/04-quiet-citrus-mono.svg`.
- **Concept Render:** `concepts/04-quiet-citrus.png`.

---

## 2. Shared Astryx Web Motion System

All animations use Astryx's native deceleration curve (`cubic-bezier(0.24, 1, 0.4, 1)`), avoid layout-triggering properties, and disable cleanly under `@media (prefers-reduced-motion: reduce)`:

| State | Usage | Typical Duration | Concept Behavior |
|---|---|---|---|
| **Entrance** | Initial splash / hero mount | `410ms` – `680ms` | Converging crescents (`01`), staggered segment bloom (`02`), continuous `stroke-dashoffset` draw (`03`), or poised settle + leaf landing (`04`). |
| **Ambient** | Hero & landing idle | `4.2s` – `5.5s` loop | Gentle breathing (`scale(1.035)`) and micro-floating balance without distracting from numbers. |
| **Hover** | Header mark / interactive card | `175ms` – `520ms` | Pointer parallax + subtle parting (`01`), `15°` aperture iris (`02`), axis expansion (`03`), or `6°` leaf lift (`04`). |
| **AI Thinking** | "Ask Lemon" streaming response | `1.5s` – `4.8s` loop | Rhythmic balance pulse (`01`), calm aperture sweep (`02`), opposing orbital ribbon flow (`03`), or responsive botanical nod (`04`). |

---

## 3. Wiring Checklist (Once You Pick a Winner)

No production app files were modified during this exploration. Once you choose a concept (or blend traits across concepts):

1. **Reusable React Component (`frontend/src/components/LemonMark.tsx`)**
   - Wrap the winning `64×64` vector SVG with typed `size`, `variant` (`'auto' | 'light' | 'dark' | 'mono'`), and `motion` (`'idle' | 'entrance' | 'ambient' | 'hover' | 'thinking'`) props, importing `motion-tokens.css` (or scoping keyframes cleanly in `frontend/src/styles/globals.css`).
2. **Sidebar Header (`frontend/src/layout/LemonShell.tsx`)**
   - Replace the placeholder `<Icon icon={SparklesIcon} size="sm" />` inside `<SideNavHeading icon={<NavIcon icon={...} />} />` with `<LemonMark size={20} motion="hover" />`.
3. **Landing Hero & Ask Lemon (`frontend/src/pages/AskLemonLanding.tsx`)**
   - Replace `<Icon icon={SparklesIcon} size="md" color="accent" />` with `<LemonMark size={24} motion="ambient" />` (switching to `motion="thinking"` while an Ask Lemon query streams).
4. **Browser Favicon (`frontend/index.html` & `frontend/public/favicon.svg`)**
   - Export the chosen light SVG to `frontend/public/favicon.svg` (optionally with an embedded `@media (prefers-color-scheme: dark)` color switch inside the SVG `<style>`!) and add `<link rel="icon" type="image/svg+xml" href="/favicon.svg" />` in `frontend/index.html`.
5. **Production Bundle Rebuild**
   - Run `npm run build` in `frontend/` so `src/api/static/` serves the updated icon and run `uv run python -m checks.gate` to verify all backend + UI checks pass.
