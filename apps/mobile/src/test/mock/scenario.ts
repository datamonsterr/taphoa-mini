export type MockScenario =
  'auto' | 'match' | 'multi' | 'unknown' | 'ambiguous' | 'mixed';

let scenario: MockScenario = 'auto';

/** Forces what `createScan` returns. `auto` follows the scan mode; every 3rd single scan is unknown. */
export function setMockScenario(next: MockScenario): void {
  scenario = next;
}

export function getMockScenario(): MockScenario {
  return scenario;
}

export function resetMockScenario(): void {
  scenario = 'auto';
  nextScanDocument = false;
}

let nextScanDocument = false;
/** Marks only the next scan as a supplier document. */
export function setNextScanDocument(): void {
  nextScanDocument = true;
}
export function consumeNextScanDocument(): boolean {
  const result = nextScanDocument;
  nextScanDocument = false;
  return result;
}
