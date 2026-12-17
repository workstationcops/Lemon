import {StrictMode, useState} from 'react';
import {createRoot} from 'react-dom/client';
import {LayerProvider} from '@astryxdesign/core/Layer';
import {Theme} from '@astryxdesign/core/theme';
import {defaultThemeSlug, themes} from '../astryx-themes';
import {App} from './App';
import {AppErrorBoundary} from './components/AppErrorBoundary';
import './styles/globals.css';

function Root() {
  const [colorMode, setColorMode] = useState<'light' | 'dark'>(() => {
    try {
      return localStorage.getItem('lemon-color-mode') === 'dark' ? 'dark' : 'light';
    } catch {
      return 'light';
    }
  });

  function handleChangeColorMode(next: 'light' | 'dark') {
    setColorMode(next);
    try {
      localStorage.setItem('lemon-color-mode', next);
    } catch {
      // ignore storage unavailability
    }
  }

  return (
    <Theme theme={themes[defaultThemeSlug]} mode={colorMode}>
      <LayerProvider>
        <AppErrorBoundary>
          <App colorMode={colorMode} onChangeColorMode={handleChangeColorMode} />
        </AppErrorBoundary>
      </LayerProvider>
    </Theme>
  );
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <Root />
  </StrictMode>,
);
