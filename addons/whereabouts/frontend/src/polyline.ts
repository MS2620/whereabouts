/**
 * Valhalla Polyline6 decoder. Precision is ALWAYS 6 (1e6) for Valhalla shapes;
 * decoding at 5 (Google default) silently corrupts every route.
 */
export function decodePolyline6(encoded: unknown, precision = 1e6): Array<[number, number]> {
  if (typeof encoded !== "string" || encoded.length === 0) return [];
  const coords: Array<[number, number]> = [];
  let index = 0;
  let lat = 0;
  let lon = 0;

  while (index < encoded.length) {
    let result = 0;
    let shift = 0;
    let byte: number;
    do {
      byte = encoded.charCodeAt(index++) - 63;
      result |= (byte & 0x1f) << shift;
      shift += 5;
    } while (byte >= 0x20);
    const deltaLat = result & 1 ? ~(result >> 1) : result >> 1;
    lat += deltaLat;

    result = 0;
    shift = 0;
    do {
      byte = encoded.charCodeAt(index++) - 63;
      result |= (byte & 0x1f) << shift;
      shift += 5;
    } while (byte >= 0x20);
    const deltaLon = result & 1 ? ~(result >> 1) : result >> 1;
    lon += deltaLon;

    coords.push([lon / precision, lat / precision]);
  }
  return coords;
}
