import type {ComponentProps} from 'react';
import {HStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Text} from '@astryxdesign/core/Text';

interface StatusTextProps {
  variant: ComponentProps<typeof StatusDot>['variant'];
  label: string;
}

/** A status dot with its meaning written next to it, so colour is never the only sign. */
export function StatusText({variant, label}: StatusTextProps) {
  return (
    <HStack gap={2} vAlign="center">
      <StatusDot variant={variant} label={label} />
      <Text type="supporting" color="secondary">
        {label}
      </Text>
    </HStack>
  );
}
