import {Center} from '@astryxdesign/core/Center';
import {Spinner} from '@astryxdesign/core/Spinner';
import {VStack} from '@astryxdesign/core/Stack';
import {Text} from '@astryxdesign/core/Text';

interface RouteLoaderProps {
  label?: string;
  fullScreen?: boolean;
}

export function RouteLoader({label = 'Loading…', fullScreen = false}: RouteLoaderProps) {
  if (fullScreen) {
    return (
      <Center height="100dvh">
        <VStack gap={3} hAlign="center">
          <Spinner size="md" />
          <Text color="secondary">{label}</Text>
        </VStack>
      </Center>
    );
  }
  return (
    <Center padding={8} minHeight={160}>
      <VStack gap={3} hAlign="center">
        <Spinner size="md" />
        <Text color="secondary">{label}</Text>
      </VStack>
    </Center>
  );
}
