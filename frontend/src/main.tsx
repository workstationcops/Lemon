import {StrictMode, useEffect, useState} from 'react';
import {createRoot} from 'react-dom/client';
import {InternationalizationProvider} from '@astryxdesign/core/i18n';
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
  const [pageCorner, setPageCorner] = useState({top: 0, start: 0});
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
    // Indian dates: 03/12/2026 is 3 December, not 12 March.
    <InternationalizationProvider locale="en-IN">
      <Theme theme={themes[defaultThemeSlug]} mode={colorMode}>
        {/* Popups open over the page title, the one place at the top without buttons. */}
        <LayerProvider toast={{position: 'topStart', maxVisible: 1, inset: pageCorner}}>
          <AppErrorBoundary>
            {isClosed ? (
              <ClosedScreen />
            ) : (
              <App
                colorMode={colorMode}
                onChangeColorMode={handleChangeColorMode}
                onMovePage={setPageCorner}
              />
            )}
          </AppErrorBoundary>
        </LayerProvider>
      </Theme>
    </InternationalizationProvider>
  );
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <Root />
  </StrictMode>,
);
