import { defineConfig } from 'vitest/config'

export default defineConfig({
  test: {
    environment: 'happy-dom',
    coverage: {
      provider: 'v8',
      reporter: ['text', 'json-summary', 'json'],
      // Every source file of the page. Left out: the tests themselves, type
      // declarations, the test fixtures in src/testing, and main.tsx (it only
      // mounts <App /> into #root).
      include: ['src/**/*.{ts,tsx}'],
      exclude: ['src/**/*.test.{ts,tsx}', 'src/**/*.d.ts', 'src/testing/**', 'src/main.tsx'],
      // Where the suite stood when every file was first measured (2026-12-06).
      // Raised as tests are added; the goal is 85% of lines per file.
      thresholds: {
        lines: 29,
        functions: 23,
        branches: 21,
        statements: 27,
      },
    },
  },
})
