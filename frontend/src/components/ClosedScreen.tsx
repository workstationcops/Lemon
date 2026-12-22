import {Center} from '@astryxdesign/core/Center';
import {EmptyState} from '@astryxdesign/core/EmptyState';

/** Shown after "Quit Lemon". Must be in the first bundle: the server is gone by now. */
export function ClosedScreen() {
  return (
    <Center height="100dvh">
      <EmptyState
        title="Lemon is closed"
        description="Your books are saved. You can close this tab. To use Lemon again, open it from the Start menu or your desktop."
      />
    </Center>
  );
}
