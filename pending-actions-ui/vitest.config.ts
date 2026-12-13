// Location: job-tracker/pending-actions-ui/vitest.config.ts — part of the job-tracker repo (sbecker11/job-tracker)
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
      // Every measured file needs 85% of its lines covered, or `npm test` fails
      // (rule and the other places this number is written: ../COVERAGE.md).
      // Branches, functions and statements are reported, not gated.
      thresholds: {
        perFile: true,
        lines: 85,
      },
    },
  },
})
