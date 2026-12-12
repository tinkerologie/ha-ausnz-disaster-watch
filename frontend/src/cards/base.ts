/**
 * Base class for every Disaster Watch card.
 *
 * - One config entry per card: the `device` option (device selector filtered to the
 *   integration) picks the entry, defaulting to the first one (#26).
 * - `shouldUpdate` re-renders only when the card's own entities change (#33).
 * - Sections view sizing (`getGridOptions`), masonry sizing (`getCardSize`) and an
 *   `embedded` mode used by the all-in-one card (no `ha-card` frame).
 */
import { html, LitElement, nothing, type PropertyValues, type TemplateResult } from "lit";
import { DOMAIN, KEY, type EntityKey } from "../const";
import { openMoreInfo } from "../ha/actions";
import {
  entityIdFor,
  entryIdForDevice,
  geoLocationsFor,
  integrationDevices,
  isIntegrationDevice,
  resolveDevice,
  stateFor,
} from "../ha/entities";
import { AREA_MODES, areaFilter, councilArea, type AreaFilter, type AreaMode } from "../model/area";
import { preloadHaElements } from "../ha/preload";
import { t, type TranslationKey } from "../localize/localize";
import { alert, pruneDetachedRows } from "../components/render";
import { cardStyles } from "../styles";
import type { BaseCardConfig, HaFormSchema, HomeAssistant, LovelaceGridOptions } from "../types";

export abstract class DisasterCard<C extends BaseCardConfig = BaseCardConfig> extends LitElement {
  static override properties = {
    hass: { attribute: false },
    embedded: { type: Boolean, reflect: true },
    _config: { state: true },
  };

  static override styles = [cardStyles];

  declare hass?: HomeAssistant;
  declare embedded: boolean;
  protected declare _config?: C;

  constructor() {
    super();
    this.embedded = false;
  }

  /** Translation key of the default card title. */
  protected abstract readonly titleKey: TranslationKey;

  /** Registry entities (by translation key) this card renders from. */
  protected entityKeys(): readonly EntityKey[] {
    return [];
  }

  /**
   * Default of the card's `area` option (#94), or undefined when the card has none. Lists
   * of local services default to the council; hazard cards to the radius, because a
   * hazard just over the council border still matters.
   */
  static readonly defaultArea?: AreaMode;

  /** Whether this card renders the entry's geolocation incidents. */
  protected readonly usesIncidents: boolean = false;

  /** Whether this card currently needs geolocation incident updates. */
  protected tracksIncidents(): boolean {
    return this.usesIncidents;
  }

  /** Extra entity IDs this card renders from (cameras). */
  protected extraEntityIds(_hass: HomeAssistant): string[] {
    return [];
  }

  /** Card body (inside `ha-card`, or a section in embedded mode). */
  protected abstract renderBody(hass: HomeAssistant, config: C): TemplateResult;

  /** Validate a card configuration; throw to make HA show its error card / YAML editor. */
  static validateConfig(config: BaseCardConfig): void {
    if (!config || typeof config !== "object") throw new Error("Invalid configuration");
    if (config.device !== undefined && typeof config.device !== "string") {
      throw new Error("'device' must be a device ID");
    }
    if (config.title !== undefined && typeof config.title !== "string") {
      throw new Error("'title' must be text");
    }
    assertChoice(config as unknown as Record<string, unknown>, "area", AREA_MODES);
  }

  setConfig(config: C): void {
    (this.constructor as typeof DisasterCard).validateConfig(config);
    this._config = { ...config };
  }

  get config(): C | undefined {
    return this._config;
  }

  protected get deviceId(): string | undefined {
    return this.hass ? resolveDevice(this.hass, this._config?.device) : undefined;
  }

  protected get entryId(): string | undefined {
    return this.hass ? entryIdForDevice(this.hass, this.deviceId) : undefined;
  }

  protected entityId(key: EntityKey): string | undefined {
    return this.hass ? entityIdFor(this.hass, this.deviceId, key) : undefined;
  }

  protected cardTitle(): string {
    return this._config?.title || t(this.hass, this.titleKey);
  }

  /** The card's council-area filter (#94); everything passes on a card without the option. */
  protected areaFilter(hass: HomeAssistant): AreaFilter {
    const defaultArea = (this.constructor as typeof DisasterCard).defaultArea;
    if (!defaultArea) return areaFilter("radius", undefined);
    const level = stateFor(hass, this.deviceId, KEY.highestWarningLevel);
    return areaFilter(this._config?.area ?? defaultArea, councilArea(level?.attributes.council_area));
  }

  /** Short hint when the card asks for the council but its boundary is unknown (#94). */
  protected areaHint(hass: HomeAssistant, filter: AreaFilter): TemplateResult | typeof nothing {
    return filter.fallback ? html`<span class="secondary">${t(hass, "area.fallback")}</span>` : nothing;
  }

  protected moreInfo(entityId: string | undefined): void {
    openMoreInfo(this, entityId);
  }

  /** Entity IDs whose state changes must re-render this card. */
  trackedEntityIds(hass: HomeAssistant): string[] {
    const device = resolveDevice(hass, this._config?.device);
    const ids: string[] = [];
    const keys = [...this.entityKeys()];
    // The council area comes from the highest warning level sensor (#94)
    if ((this.constructor as typeof DisasterCard).defaultArea) keys.push(KEY.highestWarningLevel);
    for (const key of keys) {
      const id = entityIdFor(hass, device, key);
      if (id) ids.push(id);
    }
    if (this.tracksIncidents()) {
      for (const s of geoLocationsFor(hass, entryIdForDevice(hass, device))) ids.push(s.entity_id);
    }
    ids.push(...this.extraEntityIds(hass));
    return ids;
  }

  protected override shouldUpdate(changed: PropertyValues<this>): boolean {
    if (!changed.has("hass") || changed.size > 1) return true;
    const oldHass = changed.get("hass") as HomeAssistant | undefined;
    const hass = this.hass;
    if (!oldHass || !hass) return true;
    if (
      oldHass.entities !== hass.entities ||
      oldHass.devices !== hass.devices ||
      oldHass.locale !== hass.locale ||
      oldHass.themes?.darkMode !== hass.themes?.darkMode
    ) {
      return true;
    }
    const ids = new Set([...this.trackedEntityIds(oldHass), ...this.trackedEntityIds(hass)]);
    for (const id of ids) {
      if (oldHass.states[id] !== hass.states[id]) return true;
    }
    return false;
  }

  override connectedCallback(): void {
    super.connectedCallback();
    void preloadHaElements();
  }

  protected override updated(changed: PropertyValues<this>): void {
    super.updated(changed);
    // Rows removed by this render (show less, a filter, an incident ending): see pruneDetachedRows
    pruneDetachedRows(this.renderRoot);
  }

  getCardSize(): number {
    return 3;
  }

  getGridOptions(): LovelaceGridOptions {
    return { columns: 12, rows: "auto", min_columns: 6 };
  }

  /** Notice shown instead of the body when there is no entry to show. */
  private renderSetupState(hass: HomeAssistant): TemplateResult | undefined {
    if (integrationDevices(hass).length === 0) {
      return html`<div class="content">${alert("info", t(hass, "state.not_set_up"))}</div>`;
    }
    if (this._config?.device && !isIntegrationDevice(hass, this._config.device)) {
      return html`<div class="content">${alert("warning", t(hass, "state.device_missing"))}</div>`;
    }
    return undefined;
  }

  protected override render(): TemplateResult | typeof nothing {
    if (!this._config || !this.hass) return nothing;
    const body = this.renderSetupState(this.hass) ?? this.renderBody(this.hass, this._config);
    if (this.embedded) {
      return html`<section class="embedded" aria-label=${this.cardTitle()}>${body}</section>`;
    }
    return html`<ha-card>${body}</ha-card>`;
  }
}

/** First integration device, for `getStubConfig` (card picker preview). */
export function stubConfig(hass: HomeAssistant | undefined): { device?: string } {
  const device = hass ? integrationDevices(hass)[0] : undefined;
  return device ? { device } : {};
}

/** Editor field for the `area` option (#94). */
export function areaSchema(defaultArea: AreaMode): HaFormSchema {
  return {
    name: "area",
    default: defaultArea,
    selector: {
      select: {
        mode: "dropdown",
        options: AREA_MODES.map((value) => ({ value, label: t(undefined, `editor.area.${value}` as TranslationKey) })),
      },
    },
  };
}

/** Editor fields every card has. */
export function baseSchema(): HaFormSchema[] {
  return [
    { name: "device", selector: { device: { filter: { integration: DOMAIN } } } },
    { name: "title", selector: { text: {} } },
  ];
}

const LABELS: Record<string, TranslationKey> = {
  device: "editor.device",
  title: "editor.title",
  max_items: "editor.max_items",
  show_planned_burns: "editor.show_planned_burns",
  show_nearby_councils: "editor.show_nearby_councils",
  area: "editor.area",
  categories: "editor.categories",
  refresh_interval: "editor.refresh_interval",
  zoom: "editor.zoom",
  radar: "editor.radar",
  radar_opacity: "editor.radar_opacity",
  satellite_layer: "editor.satellite_layer",
  show_cyclone_tracks: "editor.show_cyclone_tracks",
  cards: "editor.cards",
};

const HELPERS: Record<string, TranslationKey> = {
  device: "editor.device_helper",
  title: "editor.title_helper",
  max_items: "editor.max_items_helper",
  show_planned_burns: "editor.show_planned_burns_helper",
  show_nearby_councils: "editor.show_nearby_councils_helper",
  area: "editor.area_helper",
  categories: "editor.categories_helper",
  refresh_interval: "editor.refresh_interval_helper",
  zoom: "editor.zoom_helper",
  radar: "editor.radar_helper",
  satellite_layer: "editor.satellite_layer_helper",
  show_cyclone_tracks: "editor.show_cyclone_tracks_helper",
  cards: "editor.cards_helper",
};

export const computeLabel = (schema: HaFormSchema): string | undefined => {
  const key = LABELS[schema.name];
  return key ? t(undefined, key) : undefined;
};

export const computeHelper = (schema: HaFormSchema): string | undefined => {
  const key = HELPERS[schema.name];
  return key ? t(undefined, key) : undefined;
};

export function assertPositiveInt(config: Record<string, unknown>, name: string, min = 1, max = 1000): void {
  const value = config[name];
  if (value === undefined || value === null) return;
  if (typeof value !== "number" || !Number.isInteger(value) || value < min || value > max) {
    throw new Error(`'${name}' must be a whole number from ${min} to ${max}`);
  }
}

export function assertNumber(config: Record<string, unknown>, name: string, min: number, max: number): void {
  const value = config[name];
  if (value === undefined || value === null) return;
  if (typeof value !== "number" || !Number.isFinite(value) || value < min || value > max) {
    throw new Error(`'${name}' must be a number from ${min} to ${max}`);
  }
}

export function assertBoolean(config: Record<string, unknown>, name: string): void {
  const value = config[name];
  if (value !== undefined && typeof value !== "boolean") throw new Error(`'${name}' must be true or false`);
}

export function assertChoice(config: Record<string, unknown>, name: string, allowed: readonly string[]): void {
  const value = config[name];
  if (value === undefined || value === null) return;
  if (typeof value !== "string" || !allowed.includes(value)) {
    throw new Error(`'${name}' must be one of: ${allowed.join(", ")}`);
  }
}

export function assertList(config: Record<string, unknown>, name: string, allowed: readonly string[]): void {
  const value = config[name];
  if (value === undefined || value === null) return;
  if (!Array.isArray(value) || value.some((item) => typeof item !== "string" || !allowed.includes(item))) {
    throw new Error(`'${name}' must be a list of: ${allowed.join(", ")}`);
  }
}
