import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig({
  plugins: [vue()],
  envDir: '.',
  server: { proxy: { '/api': 'http://127.0.0.1:8088', '/login': 'http://127.0.0.1:8088', '/logout': 'http://127.0.0.1:8088' } }
})
