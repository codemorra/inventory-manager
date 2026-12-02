import js from "@eslint/js";
import globals from "globals";
import tseslint from "typescript-eslint";

export default tseslint.config(
  {
    ignores: [
      "dist/**",
      "node_modules/**",
      "drizzle/**",
      ".venv/**",
      "src/docs-assets/swagger-ui/**",
      "src/docs-assets/redoc/**",
    ],
  },
  js.configs.recommended,
  {
    files: ["src/docs-assets/swagger-init.js"],
    languageOptions: { globals: globals.browser },
  },
  ...tseslint.configs.recommended,
  {
    languageOptions: { globals: globals.node },
    rules: {
      "@typescript-eslint/no-unused-vars": [
        "error",
        { argsIgnorePattern: "^_" },
      ],
    },
  },
);
