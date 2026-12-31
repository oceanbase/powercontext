/*
Copyright (c) 2026 OceanBase.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/
import path from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

const root = path.dirname(fileURLToPath(import.meta.url));
const emptyAsset = path.join(root, "tests/empty-asset.ts");
const lottieStub = path.join(root, "tests/lottie-stub.ts");

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: [
      { find: /^@oceanbase\/icons$/, replacement: "@oceanbase/icons/es/index.js" },
      { find: /^@ant-design\/icons$/, replacement: "@ant-design/icons/es/index.js" },
      { find: /^lottie-web$/, replacement: lottieStub },
      { find: /^.*\.(woff2?|ttf|eot|svg|png|jpe?g|css|less|scss)$/, replacement: emptyAsset },
    ],
  },
  test: {
    environment: "jsdom",
    testTimeout: 15000,
    include: ["tests/**/*.test.{ts,tsx}"],
    deps: {
      optimizer: {
        web: {
          enabled: true,
          include: [
            "react",
            "react-dom",
            "react/jsx-runtime",
            "react/jsx-dev-runtime",
            "@ant-design/icons",
            "@oceanbase/design",
            "@oceanbase/design/es/locale/zh-CN",
            "@oceanbase/icons",
            "@oceanbase/ui",
          ],
          esbuildOptions: {
            plugins: [
              {
                name: "stub-fonts",
                setup(build) {
                  build.onLoad({ filter: /\.(woff2?|ttf|eot)$/ }, () => ({
                    contents: 'export default "";',
                    loader: "js",
                  }));
                },
              },
            ],
          },
        },
      },
    },
  },
});
