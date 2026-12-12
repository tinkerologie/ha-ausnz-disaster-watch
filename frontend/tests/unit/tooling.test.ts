import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { delimiter, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
// @ts-expect-error -- plain ES module without types
import { check } from "../../scripts/check-modern.mjs";
import { fetchRadarFrames, parseRadarFrames, radarTileUrl, resetRadarCache } from "../../src/cards/map/rainviewer";

const ids = (text: string) => (check(text) as { id: string }[]).map((f) => f.id);

describe("lint:modern (#42)", () => {
  it.each([
    ["color: #fff;", "hex-colour"],
    ["background: rgba(0, 0, 0, 0.5);", "rgb-hsl"],
    ["font-family: var(--paper-font-body1_-_font-family);", "paper-var"],
    ["<paper-button>", "legacy-elements"],
    ["<mwc-button>", "legacy-elements"],
    ["<ha-chip label=x>", "ha-chip"],
    ["return '\u{1F6A8}';", "emoji"],
    ["el.innerHTML = x;", "unsafe-html"],
    ['import { x } from "custom-card-helpers";', "custom-card-helpers"],
    ["  @property() foo;", "decorators"],
    ["src=/api/camera_proxy/camera.x", "camera-proxy"],
    ['<a href="#">', "href-hash"],
    ['<a href="/map">', "internal-href"],
    ["<div @click=${x}>", "div-click"],
    ["custom:aus-disaster-card", "legacy-card"],
    ["--mdc-theme-primary: x;", "mdc-vars"],
    ['<ha-md-list-item type="button">', "removed-2026-11"],
    ["</ha-md-list>", "removed-2026-11"],
    ["<ha-formfield .label=${x}>", "removed-2026-11"],
    ["<ha-list>", "removed-2026-12"],
    ["<ha-list-item>", "removed-2026-12"],
    ["<ha-check-list-item>", "removed-2026-12"],
    ["<ha-radio-list-item>", "removed-2026-12"],
    ["--md-list-item-leading-space: 0;", "md-vars"],
    ["--md-assist-chip-outline-color: x;", "md-vars"],
  ])("flags %s", (text, rule) => {
    expect(ids(text)).toContain(rule);
  });

  it.each([
    "color: var(--primary-text-color);",
    "--mdc-icon-size: var(--ha-space-4);",
    "<ha-chip-set>",
    "<ha-assist-chip>",
    "<ha-list-base>",
    '<ha-list-item-button role="button">',
    "--ha-row-item-gap: var(--ha-space-3);",
    "custom:ausnz-disaster-card",
    "`&#${c}`;",
    '<a href="https://example.com">',
    "x // lint-modern-ignore camera-proxy: signed /api/camera_proxy/",
  ])("allows %s", (text) => {
    expect(ids(text)).toEqual([]);
  });
});

describe("RainViewer (#41)", () => {
  const json = {
    host: "https://tilecache.rainviewer.com",
    generated: 10,
    radar: {
      past: Array.from({ length: 13 }, (_, i) => ({ time: 1000 + i * 600, path: `/v2/radar/${i}` })),
      nowcast: [],
    },
  };

  it("keeps the latest past frames, oldest first", () => {
    const data = parseRadarFrames(json, 7);
    expect(data.frames).toHaveLength(7);
    expect(data.frames[0]!.path).toBe("/v2/radar/6");
    expect(data.frames.at(-1)!.path).toBe("/v2/radar/12");
    expect(radarTileUrl(data.host, data.frames[0]!)).toBe(
      "https://tilecache.rainviewer.com/v2/radar/6/256/{z}/{x}/{y}/2/1_1.png",
    );
  });

  it("rejects unusable payloads", () => {
    expect(() => parseRadarFrames({})).toThrow();
    expect(() => parseRadarFrames({ host: "http://insecure", radar: { past: json.radar.past } })).toThrow();
    expect(() => parseRadarFrames({ host: json.host, radar: { past: [] } })).toThrow();
  });

  it("fetches at most every 10 minutes and shares the result", async () => {
    resetRadarCache();
    let calls = 0;
    const fetcher = (async () => {
      calls += 1;
      return { ok: true, json: async () => json } as Response;
    }) as typeof fetch;
    await Promise.all([fetchRadarFrames(0, fetcher), fetchRadarFrames(0, fetcher)]);
    await fetchRadarFrames(9 * 60 * 1000, fetcher);
    expect(calls).toBe(1);
    await fetchRadarFrames(11 * 60 * 1000, fetcher);
    expect(calls).toBe(2);
  });

  it("surfaces outages", async () => {
    resetRadarCache();
    const fetcher = (async () => ({ ok: false, status: 429 }) as Response) as typeof fetch;
    await expect(fetchRadarFrames(0, fetcher)).rejects.toThrow("429");
  });
});

describe("lint:drift (#42)", () => {
  const script = fileURLToPath(new URL("../../scripts/check-ha-drift.mjs", import.meta.url));
  const venv = fileURLToPath(new URL("../../../.local/ha-venv/lib", import.meta.url));
  const run = (env: Record<string, string>) =>
    spawnSync(process.execPath, [script], { env: { PATH: process.env.PATH ?? "", ...env }, encoding: "utf8" });

  it("fails when an explicit HASS_FRONTEND does not exist", () => {
    const result = run({ HASS_FRONTEND: join(tmpdir(), "adw-no-such-frontend") });
    expect(result.status).toBe(1);
    expect(result.stderr).toContain("is not a directory");
  });

  it("checks against an explicit HASS_FRONTEND", () => {
    const dir = mkdtempSync(join(tmpdir(), "adw-frontend-"));
    try {
      writeFileSync(join(dir, "app.js"), "// no tokens here");
      const result = run({ HASS_FRONTEND: dir });
      expect(result.status).toBe(1);
      expect(result.stderr).toContain(`not found in ${dir}`);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("checks every frontend in a HASS_FRONTEND list", () => {
    const dirs = [mkdtempSync(join(tmpdir(), "adw-frontend-a-")), mkdtempSync(join(tmpdir(), "adw-frontend-b-"))];
    try {
      for (const dir of dirs) writeFileSync(join(dir, "app.js"), "// no tokens here");
      const result = run({ HASS_FRONTEND: dirs.join(delimiter) });
      expect(result.status).toBe(1);
      for (const dir of dirs) expect(result.stderr).toContain(`not found in ${dir}`);
    } finally {
      for (const dir of dirs) rmSync(dir, { recursive: true, force: true });
    }
  });

  it.skipIf(existsSync(venv))("finds hass_frontend in ~/.local/ha-venv", () => {
    const home = mkdtempSync(join(tmpdir(), "adw-home-"));
    try {
      const frontend = join(home, ".local", "ha-venv", "lib", "python3.14", "site-packages", "hass_frontend", "frontend_latest");
      mkdirSync(frontend, { recursive: true });
      writeFileSync(join(frontend, "app.js"), "// no tokens here");
      const result = run({ HOME: home });
      expect(result.status).toBe(1);
      expect(result.stderr).toContain(`not found in ${frontend}`);
    } finally {
      rmSync(home, { recursive: true, force: true });
    }
  });

  it.skipIf(existsSync(venv))("fails instead of skipping when required and no frontend is found", () => {
    const home = mkdtempSync(join(tmpdir(), "adw-home-"));
    try {
      expect(run({ HOME: home }).status).toBe(0);
      const result = run({ HOME: home, LINT_DRIFT_REQUIRED: "1" });
      expect(result.status).toBe(1);
      expect(result.stderr).toContain("no installed hass_frontend found");
    } finally {
      rmSync(home, { recursive: true, force: true });
    }
  });
});
