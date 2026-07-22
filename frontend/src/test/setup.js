// Vitest global setup. The file is referenced from vite.config.js `test.setupFiles`.
//
// We deliberately keep this minimal: no jest-dom extension. Tests assert
// against the standard DOM API (querySelector, textContent) so the test
// surface stays close to what jsdom actually implements.
export {}
