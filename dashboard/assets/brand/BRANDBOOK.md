# Nexus Memory - Brand Style Guide

> Version 1.0 | 20 June 2026
> A living document. Expand with every design update.

---

## 1. Logo Files

| File | Format | Usage |
|-------|--------|-----------|
| `nexus-logo-vertical.png` | 544x619 | Social media, GitHub profile, app icon |
| `nexus-logo-horizontal-slogan.png` | 614x220 | README header, website hero, banner |
| `nexus-logo-horizontal-no-slogan.png` | 602x210 | Navigation bar, footer, business card |
| `nexus-logo-square.png` | 325x385 | Avatar, favicon, thumbnail |
| `nexus-icon.png` | 325x265 | App icon, watermark, favicon |

---

## 2. Color Palette

### Primary Colors

| Color | HEX | RGB | CMYK | Pantone | Usage |
|-------|-----|-----|------|---------|------------|
| **Purple** | `#954EFF` | 149, 78, 255 | 42, 69, 0, 0 | Pantone 2725 C | Left brain hemisphere, "Use" in the slogan |
| **Cyan** | `#02C1FF` | 2, 193, 255 | 99, 24, 0, 0 | Pantone 319 C | Right brain hemisphere, "Remember" in the slogan |
| **White** | `#DEDDDE` | 222, 221, 222 | 0, 0, 0, 13 | Pantone 663 C | NEXUS text |

### Secondary Colors

| Color | HEX | RGB | Usage |
|-------|-----|-----|------------|
| **Gradient Purple** | `#9769EC` | 151, 105, 236 | Average value purple |
| **Gradient Cyan** | `#119BE9` | 17, 155, 233 | Average value cyan |

### Background Colors

| Color | HEX | RGB | Usage |
|-------|-----|-----|------------|
| **Dark Background** | `#050810` | 5, 8, 16 | Logo background, dark mode |
| **Pure Black** | `#000000` | 0, 0, 0 | Outer area, frame |

### MEMORY Text Gradient

The gradient runs left to right from cyan to purple:

```
Cyan (#02C1FF) → Purple (#954EFF)
```

### Divider Line Gradient (Horizontal with Slogan)

The gradient runs from top to bottom:

```
Purple (#954EFF) [top] → Cyan (#02C1FF) [bottom]
```

---

## 3. Typography

### House Typeface

The ChatGPT-generated typeface is a **geometric sans-serif** in the style of:

- **Google Inter Bold** (web substitute, free via Google Fonts)
- **Alternative:** SF Pro Display Bold (macOS system font)
- **Open source alternative:** Manrope Bold

| Use | Weight | Relative size |
|---------|---------|---------------|
| **NEXUS** | Bold (700) | 100% (reference) |
| **MEMORY** | Bold (700) | ~80% of NEXUS |
| **Tagline 1** ("The Memory Hub...") | Regular (400) | ~40% of NEXUS |
| **Tagline 2** ("Remember once...") | Regular (400) | ~40% of NEXUS |

### Letter Spacing

- NEXUS: Normal (0em)
- MEMORY: Slightly tracked (letter-spacing: 0.02em)
- Taglines: Normal (0em)

---

## 4. Logo Usage

### Minimum Sizes

| Variant | Minimum width | Minimum height |
|----------|--------------|--------------|
| Horizontal | 300px | 100px |
| Vertical | 200px | 230px |
| Square | 120px | 140px |
| Icon only | 48px | 40px |

### Clear Space

The free space around the logo must be at least **25% of the logo height**.

```
┌─────────────────────────────┐
│                             │
│   ┌─────────────────┐       │
│   │   NEXUS MEMORY  │       │
│   └─────────────────┘       │
│                             │
└─────────────────────────────┘
  ←───── Clear Space ──────→
```

### Allowed Backgrounds

| Background | allowed? |
|------------|----------|
| `#050810` (Dark Background) | ✅ Optimal |
| `#000000` (Pure Black) | ✅ Good |
| `#1a1a2e` (Dark Navy) | ✅ Acceptable |
| White (`#FFFFFF`) | ❌ Not allowed |
| Gray < `#333333` | ❌ Not allowed |
| Colorful backgrounds | ❌ Not allowed |

### Prohibited Uses

- ❌ Stretch, squash, or distort the logo
- ❌ Change or swap colors
- ❌ Add shadows or glow effects (already included in the logo)
- ❌ Rotate or tilt the logo
- ❌ Use the logo on a light background
- ❌ Use logo elements individually without approval
- ❌ Use the slogan without the logo

---

## 5. Logo Variants

### 5.1 Vertical

```
   ┌─────────────┐
   │   [BRAIN]   │
   │             │
   │   NEXUS     │
   │   MEMORY    │
   │ ─────────── │
   │ The Memory  │
   │ Hub for AI  │
   │ Agents.     │
   │ Remember    │
   │ once. Use   │
   │ forever.    │
   └─────────────┘
```

Usage: social media profiles, GitHub org page, App Store

### 5.2 Horizontal with Slogan

```
┌──────────────────────────────────────┐
│ [BRAIN]  │ NEXUS                     │
│          │ MEMORY                    │
│          │ ──────────                │
│          │ The Memory Hub for AI...  │
│          │ Remember once. Use forever│
└──────────────────────────────────────┘
```

Usage: README header, website hero, Discord banner

### 5.3 Horizontal without Slogan

```
┌──────────────────────────┐
│ [BRAIN]    NEXUS          │
│            MEMORY         │
└──────────────────────────┘
```

Usage: navigation bar, footer, business card

### 5.4 Square

```
   ┌─────────┐
   │[BRAIN ] │
   │         │
   │ NEXUS   │
   │ MEMORY  │
   └─────────┘
```

Usage: avatar, thumbnail, app icon

### 5.5 Icon (brain only)

```
   ┌─────┐
   │BRAIN│
   └─────┘
```

Usage: favicon, watermark, loading spinner

---

## 6. The Brain Icon

### Design Concept

The brain icon is split vertically and tells a story:

| Half | Color | Style | Meaning |
|---------|-------|------|-----------|
| **Left** | Purple (#954EFF) | Organic, dense, closed | Human memory - complex, intricate |
| **Right** | Cyan (#02C1FF) | Geometric, open, with protruding nodes | Digital connection - clean, structured, open to the future |

### The Protruding Nodes

The right brain hemisphere has 4-8 circuit nodes that protrude beyond the outer contour. These are:

- Of varying length (not symmetrical)
- Symbolize connection points to the outside (APIs, agents, systems)
- Break the symmetrical outer shape
- Give the icon dynamism and "openness"

**These nodes must NOT be removed, moved, or symmetrized.**

---

## 7. Slogan Usage

### Tagline 1: "The Memory Hub for AI Agents."

- Positioning: subtitle below MEMORY
- Color: White (#DEDDDE)
- Font size: ~40% of NEXUS

### Tagline 2: "Remember once. Use forever."

- "Remember" = Cyan (#02C1FF)
- "once." = White (#DEDDDE)
- "Use" = Purple (#954EFF)
- "forever." = White (#DEDDDE)

**Never change the color assignment.**

---

## 8. File Formats

| Format | Usage | Availability |
|--------|------------|---------------|
| **PNG** | Web, README, social media | ✅ All 5 variants |
| **SVG** | Scalable applications | Planned (with embedded PNG) |
| **ICO** | Favicon | Derivable from icon |
| **PDF** | Print, business cards | Planned |

---

## 9. Sources and Credits

- **Design:** created externally (ChatGPT-generated)
- **Vectorization/adaptation:** agent (Hermes)
- **Source:** desktop SVG (NexusMemory_SVG-Vertikal.svg)
- **License:** proprietary - Nexus Memory project

---

*This brandbook is binding for all use of the Nexus Memory logo.*
