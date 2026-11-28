import { defineConfig } from 'vite'

// iPhone で HTTPS が要るとき、トンネル経由の URL でも開けるようにする
const tunnels = ['.lhr.life', '.trycloudflare.com']

export default defineConfig({
  server: { host: true, port: 5173, allowedHosts: tunnels },
  preview: { host: true, port: 5173, allowedHosts: tunnels },
  build: { target: 'esnext' },
})
