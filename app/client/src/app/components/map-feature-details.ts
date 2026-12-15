import type { FeatureDetails, FeatureDetailField } from '../core/types';

const MAX_FIELDS = 14;
const MAX_TEXT = 240;
const MAX_METADATA_CHARS = 20000;

const LINK_KEYS = ['occurrenceUrl', 'url', 'source_url', 'sourceUrl', 'official_url', 'officialUrl'];
// Identity, presentation and bookkeeping keys that are not details worth listing.
const HIDDEN_KEYS = new Set([
  'id', 'metadata', 'category', 'name', 'label', 'units', 'request_parameters', 'windArrow',
  'latitude', 'longitude', 'type', 'location_ref', 'partial', 'result_status', 'fetched_at', 'resolved_at', 'timezone',
  // Open-Meteo repeats relative_humidity_2m and surface_pressure under these names.
  'humidity', 'pressure',
]);
const SECRET_KEY = /token|secret|password|credential|api.?key|authorization/i;
const TIME_KEY = /(^|_)(time|timestamp|date)$|Date$|Time$/;
// Open-Meteo style units that describe a format, not a quantity.
const NON_UNITS = new Set(['iso8601', 'unixtime', 'wmo code', 'seconds']);

const LABELS: Record<string, string> = {
  magnitude: 'Magnitude',
  depth_km: 'Depth',
  pm2_5: 'PM2.5',
  pm10: 'PM10',
  temperature_2m: 'Temperature',
  relative_humidity_2m: 'Relative humidity',
  surface_pressure: 'Surface pressure',
  eventDate: 'Observed',
  basisOfRecord: 'Basis of record',
  datasetTitle: 'Dataset',
  coordinateUncertaintyInMeters: 'Coordinate uncertainty',
  scientificName: 'Scientific name',
};
// Units implied by the key itself when the provider declares none.
const IMPLIED_UNITS: Record<string, string> = {
  depth_km: 'km',
  coordinateUncertaintyInMeters: 'm',
};

// Headline measurements come first; everything else keeps provider order.
const PRIORITY_KEYS = ['magnitude', 'depth_km', 'time'];
const priority = (key: string): number => {
  const index = PRIORITY_KEYS.indexOf(key);
  return index === -1 ? PRIORITY_KEYS.length : index;
};

const humanize = (key: string): string => {
  const words = key
    .replace(/_\d+m$/, '')
    .replace(/([a-z0-9])([A-Z])/g, '$1 $2')
    .replaceAll('_', ' ')
    .trim()
    .toLowerCase();
  return words.charAt(0).toUpperCase() + words.slice(1);
};

const safeUrl = (value: unknown): string | null => {
  if (typeof value !== 'string') {
    return null;
  }
  try {
    const parsed = new URL(value.trim());
    return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? parsed.href.slice(0, 500) : null;
  } catch {
    return null;
  }
};

const parseObject = (value: unknown): Record<string, unknown> => {
  if (typeof value === 'string' && value.length <= MAX_METADATA_CHARS && value.trim().startsWith('{')) {
    try {
      const parsed: unknown = JSON.parse(value);
      return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed as Record<string, unknown> : {};
    } catch {
      return {};
    }
  }
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};
};

const formatTime = (value: string | number): string | null => {
  if (typeof value === 'number') {
    // Map layers carry epoch milliseconds; anything smaller is not a timestamp.
    const date = new Date(value);
    return value > 1e11 && !Number.isNaN(date.getTime()) ? `${date.toISOString().slice(0, 16).replace('T', ' ')} UTC` : null;
  }
  return /^\d{4}-\d{2}-\d{2}T/.test(value) ? value.replace('T', ' ').replace(/\.\d+/, '').slice(0, 25) : null;
};

const formatValue = (key: string, value: unknown): string | null => {
  if (typeof value === 'boolean') {
    return value ? 'Yes' : 'No';
  }
  if (typeof value === 'number' && Number.isFinite(value)) {
    return (TIME_KEY.test(key) ? formatTime(value) : null) ?? String(Number(value.toFixed(3)));
  }
  if (typeof value === 'string') {
    const text = value.replace(/\s+/g, ' ').trim();
    if (!text || text === '<redacted>' || /^https?:\/\//i.test(text)) {
      return null;
    }
    return (TIME_KEY.test(key) ? formatTime(text) : null) ?? text.slice(0, MAX_TEXT);
  }
  return null;
};

/** Build panel details for a clicked map feature from the properties already in the browser. */
export const buildFeatureDetails = (
  overlay: { id: string; label: string; provider?: string | null },
  properties: Record<string, unknown>,
): FeatureDetails | undefined => {
  const metadata = parseObject(properties['metadata']);
  const declaredUnits = parseObject(metadata['units']);
  const merged: Record<string, unknown> = { ...properties, ...Object.fromEntries(Object.entries(metadata).filter(([key]) => !(key in properties))) };
  const keys = Object.keys(merged).sort((a, b) => priority(a) - priority(b));
  const title = [properties['name'], properties['label']].find((item) => typeof item === 'string' && item.trim());
  const fields: FeatureDetailField[] = [];
  for (const key of keys) {
    const raw = merged[key];
    if (HIDDEN_KEYS.has(key) || SECRET_KEY.test(key) || LINK_KEYS.includes(key) || /url$/i.test(key)) {
      continue;
    }
    const value = formatValue(key, raw);
    // Skip text already on the panel (the title, or the same time under another key).
    if (value === null || (typeof raw === 'string' && (value === title || fields.some((field) => field.value === value)))) {
      continue;
    }
    const unit = declaredUnits[key] ?? IMPLIED_UNITS[key];
    fields.push({
      key,
      label: LABELS[key] ?? humanize(key),
      value: typeof raw === 'number' && typeof unit === 'string' && unit.trim() && !NON_UNITS.has(unit)
        ? `${value}${/^[%°]/.test(unit.trim()) ? '' : ' '}${unit.trim()}`
        : value,
    });
    if (fields.length >= MAX_FIELDS) {
      break;
    }
  }
  const sourceUrl = [...LINK_KEYS.map((key) => properties[key]), ...LINK_KEYS.map((key) => metadata[key])]
    .map(safeUrl)
    .find((url) => url !== null) ?? null;
  if (!fields.length && !title && !sourceUrl) {
    return undefined;
  }
  const category = typeof properties['category'] === 'string' ? humanize(properties['category']) : overlay.label;
  const featureId = String(properties['id'] ?? title ?? 'selected');
  return {
    detail_id: `${overlay.id}:${featureId}`,
    overlay_id: overlay.id,
    title: String(title ?? overlay.label).slice(0, MAX_TEXT),
    category: category.slice(0, MAX_TEXT),
    provider: overlay.provider ?? null,
    fields,
    source_url: sourceUrl,
  };
};
