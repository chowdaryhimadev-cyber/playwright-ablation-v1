import eslint from '@eslint/js';
import tseslint from 'typescript-eslint';
import globals from 'globals';
import playwright from 'eslint-plugin-playwright';

export default tseslint.config(
  {
    ignores: ['scratch/**', 'test-results/**'], // We removed output/ and tmp/ so we can lint generated files during sandbox
  },
  eslint.configs.recommended,
  ...tseslint.configs.recommended,
  playwright.configs['flat/recommended'],
  {
    files: ['**/*.spec.ts', '**/*.ts'],
    languageOptions: {
      globals: {
        ...globals.node,
        ...globals.es2021,
      },
    },
    rules: {
      // Force strict Playwright enterprise standards
      'playwright/no-wait-for-timeout': 'error',
      'playwright/no-networkidle': 'error',
      'playwright/no-element-handle': 'error',
      'playwright/no-eval': 'error',
      'playwright/no-page-pause': 'error',
      'playwright/valid-expect': 'error',
      'playwright/expect-expect': 'error',
      'playwright/no-conditional-in-test': 'error', // No if statements in tests
      'playwright/no-useless-await': 'error',
      '@typescript-eslint/no-explicit-any': 'warn',
    }
  }
);
