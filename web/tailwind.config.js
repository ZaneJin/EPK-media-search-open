/** Tailwind 构建配置。
 *
 *  为什么要有这个文件：
 * 页面原本用 https://cdn.tailwindcss.com 加载 Tailwind ——
 * 那是 407KB 的**运行时 JIT 引擎**，每次打开页面都要：
 *   1. 从 CDN 下载（实测 3.3 秒，还会间歇性断连）
 *   2. 在浏览器里扫描 DOM、生成 CSS
 *
 *  对一个「EPK数据库」来说这有两个问题：
 *   - **断网 / CDN 被墙 → 页面完全没有样式**（不是变丑，是不能用）
 *   - 每次打开都要等 3 秒
 *
 *  所以改成预编译一个静态 CSS 文件（几十 KB），跟页面一起由本地服务托管。
 *  改完页面样式后重新构建：
 *      npx tailwindcss -i web/input.css -o web/tailwind.css --minify
 *
 *  ⚠️ 生成的 web/tailwind.css 要提交进版本库 ——
 *     它是页面的一部分，不是构建产物。装了 node 的机器才需要重建。
 */

/** @type {import('tailwindcss').Config} */
const path = require("path");

module.exports = {
  // ⚠️ content 的路径是相对 **当前工作目录** 解析的，不是相对这个配置文件！
  //   之前写 "./index.html"，在仓库根跑构建时它去找 index.html ——
  //   不存在 → Tailwind 报 "No utility classes were detected" →
  //   **生成一个只有 preflight 的残废 CSS**，把原来好的那份覆盖掉了。
  //
  //   用 __dirname 拼绝对路径，就不受 CWD 影响了（在哪跑都对）。
  content: [path.join(__dirname, "index.html")],
  theme: {
    extend: {
      colors: {
        brand: {
          50: "#eff6ff",
          100: "#dbeafe",
          500: "#3b82f6",
          600: "#2563eb",
          700: "#1d4edb",
        },
        surface: {
          DEFAULT: "#f8f9ff",
          card: "#ffffff",
          dim: "#f1f5f9",
        },
      },
      fontFamily: {
        sans: ['"Noto Sans SC"', "sans-serif"],
        mono: ['"JetBrains Mono"', "monospace"],
      },
      borderRadius: {
        card: "12px",
      },
      boxShadow: {
        soft: "0 2px 10px rgba(0, 0, 0, 0.04), 0 1px 3px rgba(0, 0, 0, 0.02)",
        "soft-hover":
          "0 8px 24px rgba(37, 99, 235, 0.08), 0 2px 6px rgba(0, 0, 0, 0.04)",
      },
    },
  },
  plugins: [],
};
