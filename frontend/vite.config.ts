import {defineConfig} from 'vite';
import react from '@vitejs/plugin-react';
import stylex from '@stylexjs/unplugin';

// Lazy-only Astryx component trees stay in the route/tab chunks that import them.
// All other shared Astryx modules live in one acyclic vendor-astryx chunk so the
// built ESM graph never contains circular chunks or TDZ initialization crashes.
const LAZY_ONLY_ASTRYX_DIRS = new Set([
  'AlertDialog',
  'BottomSheet',
  'Card',
  'Chat',
  'CheckboxInput',
  'ClickableCard',
  'ContextMenu',
  'Dialog',
  'Drawer',
  'FormLayout',
  'Grid',
  'Heading',
  'HoverCard',
  'IconButton',
  'Kbd',
  'List',
  'Markdown',
  'MetadataList',
  'Section',
  'SegmentedControl',
  'Stepper',
  'Switch',
  'TabList',
  'Table',
  'TextInput',
  'Toolbar',
  'dragToSnapPoints',
]);

// Point the dev screens at a test copy of Lemon: LEMON_SERVER=http://127.0.0.1:8011 npm run dev
const LEMON_SERVER = process.env.LEMON_SERVER ?? 'http://127.0.0.1:8000';

export default defineConfig({
  base: '/static/',
  plugins: [
    stylex.vite({
      useCSSLayers: true,
    }),
    react(),
  ],
  build: {
    outDir: '../src/api/static',
    emptyOutDir: true,
    chunkSizeWarningLimit: 700,
    rollupOptions: {
      output: {
        manualChunks(id: string) {
          const cleanId = id.replace(/\\/g, '/');
          if (
            cleanId.includes('/node_modules/react/') ||
            cleanId.includes('/node_modules/react-dom/') ||
            cleanId.includes('/node_modules/scheduler/')
          ) {
            return 'vendor-react';
          }
          if (cleanId.includes('/node_modules/@heroicons/react/')) {
            return 'vendor-icons';
          }
          if (
            cleanId.includes('/node_modules/@formatjs/') ||
            cleanId.includes('/node_modules/intl-messageformat/')
          ) {
            return 'vendor-intl';
          }
          if (
            cleanId.includes('/node_modules/@astryxdesign/core/') ||
            cleanId.includes('/node_modules/@astryxdesign/theme-neutral/') ||
            cleanId.includes('/node_modules/@stylexjs/')
          ) {
            const coreMarker = '/node_modules/@astryxdesign/core/dist/';
            if (cleanId.includes(coreMarker)) {
              const rest = cleanId.split(coreMarker)[1] ?? '';
              const topDir = rest.split('/')[0]?.replace(/\.js$/, '') ?? '';
              if (LAZY_ONLY_ASTRYX_DIRS.has(topDir)) {
                return undefined;
              }
            }
            return 'vendor-astryx';
          }
          return undefined;
        },
      },
    },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': LEMON_SERVER,
      '/health': LEMON_SERVER,
    },
  },
});
