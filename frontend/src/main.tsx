import {StrictMode, useEffect, useState} from 'react';
import {createRoot} from 'react-dom/client';
import {LayerProvider} from '@astryxdesign/core/Layer';
import {Theme} from '@astryxdesign/core/theme';
import {defaultThemeSlug, themes} from '../astryx-themes';
import {App} from './App';
import {AppErrorBoundary} from './components/AppErrorBoundary';
import {ClosedScreen} from './components/ClosedScreen';
import {LEMON_CLOSED_EVENT} from './lib/constants';
import './styles/globals.css';

function Root() {
  const [colorMode, setColorMode] = useState<'light' | 'dark'>(() => {
    try {
      return localStorage.getItem('lemon-color-mode') === 'dark' ? 'dark' : 'light';
    } catch {
      return 'light';
    }
  });

  const [isClosed, setIsClosed] = useState(false);
  useEffect(() => {
    const onClosed = () => setIsClosed(true);
    window.addEventListener(LEMON_CLOSED_EVENT, onClosed);
    return () => window.removeEventListener(LEMON_CLOSED_EVENT, onClosed);
  }, []);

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
          {isClosed ? (
            <ClosedScreen />
          ) : (
            <App colorMode={colorMode} onChangeColorMode={handleChangeColorMode} />
          )}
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
