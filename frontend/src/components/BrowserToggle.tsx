import {Icon} from '@astryxdesign/core/Icon';
import {ToggleButton} from '@astryxdesign/core/ToggleButton';
import {GlobeAltIcon} from '@heroicons/react/24/outline';

export const BROWSER_PLACEHOLDER = 'Tell Lemon what to do on a website…';

interface BrowserToggleProps {
  isOn: boolean;
  onChange: (isOn: boolean) => void;
}

/** Sends the next message to the browser instead of the books. */
export function BrowserToggle({isOn, onChange}: BrowserToggleProps) {
  return (
    <ToggleButton
      label="Use browser"
      size="sm"
      icon={<Icon icon={GlobeAltIcon} size="sm" />}
      isPressed={isOn}
      onPressedChange={(next) => onChange(next)}
    />
  );
}
