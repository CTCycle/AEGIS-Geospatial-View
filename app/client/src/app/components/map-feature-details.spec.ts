import { buildFeatureDetails } from './map-feature-details';

const overlay = { id: 'quakes', label: 'EMSC Earthquakes', provider: 'emsc' };

describe('buildFeatureDetails', () => {
  it('shows an earthquake with readable labels, units, time and source link', () => {
    const details = buildFeatureDetails(overlay, {
      category: 'earthquake',
      depth_km: 22.1,
      id: '20261118_0000248',
      magnitude: 2.2,
      metadata: '{"authority":"INGV","magnitude_type":"ml","type":"ke"}',
      name: 'Northern Italy',
      time: 1795018069630,
      url: 'https://www.seismicportal.eu/eventdetails.html?unid=20261118_0000248',
    });

    expect(details?.title).toBe('Northern Italy');
    expect(details?.category).toBe('Earthquake');
    expect(details?.detail_id).toBe('quakes:20261118_0000248');
    expect(details?.fields.map((field) => [field.label, field.value])).toEqual([
      ['Magnitude', '2.2'],
      ['Depth', '22.1 km'],
      ['Time', '2026-11-18 16:07 UTC'],
      ['Authority', 'INGV'],
      ['Magnitude type', 'ml'],
    ]);
    expect(details?.source_url).toBe('https://www.seismicportal.eu/eventdetails.html?unid=20261118_0000248');
  });

  it('applies provider-declared units and hides identity, nested and secret values', () => {
    const details = buildFeatureDetails(overlay, {
      name: 'Station',
      temperature_2m: 9.2,
      wind_speed_10m: 9.7,
      weather_code: 53,
      api_key: 'abc',
      datasetKey: '<redacted>',
      metadata: JSON.stringify({
        units: { temperature_2m: '°C', wind_speed_10m: 'km/h', weather_code: 'wmo code' },
        issues: ['A'],
        request_parameters: { latitude: '1' },
      }),
    });

    expect(details?.fields).toEqual([
      { key: 'temperature_2m', label: 'Temperature', value: '9.2°C' },
      { key: 'wind_speed_10m', label: 'Wind speed', value: '9.7 km/h' },
      { key: 'weather_code', label: 'Weather code', value: '53' },
    ]);
  });

  it('accepts only http and https source links', () => {
    expect(buildFeatureDetails(overlay, { name: 'A', url: 'javascript:alert(1)' })?.source_url).toBeNull();
    expect(buildFeatureDetails(overlay, { name: 'A', occurrenceUrl: 'https://example.org/o/1' })?.source_url)
      .toBe('https://example.org/o/1');
  });

  it('keeps features with the same truncated map id apart', () => {
    const first = buildFeatureDetails(overlay, { id: 'a', name: 'One', magnitude: 1 });
    const second = buildFeatureDetails(overlay, { id: 'b', name: 'Two', magnitude: 2 });
    expect(first?.detail_id).not.toBe(second?.detail_id);
  });

  it('returns nothing for a feature with no usable properties', () => {
    expect(buildFeatureDetails(overlay, { metadata: '{}' })).toBeUndefined();
  });
});
