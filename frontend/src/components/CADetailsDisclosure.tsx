import {Collapsible} from '@astryxdesign/core/Collapsible';
import {Text} from '@astryxdesign/core/Text';
import {VStack} from '@astryxdesign/core/Stack';
import {readableSentence} from '../lib/constants';

interface CADetailsDisclosureProps {
  details: string;
}

export function CADetailsDisclosure({details}: CADetailsDisclosureProps) {
  if (!details.trim()) {
    return null;
  }
  return (
    <Collapsible
      defaultIsOpen={false}
      trigger={
        <Text type="supporting" color="secondary" weight="medium">
          Details for your CA
        </Text>
      }>
      <VStack paddingBlockStart={1} paddingBlockEnd={1}>
        <Text type="supporting" color="secondary">
          {readableSentence(details)}
        </Text>
      </VStack>
    </Collapsible>
  );
}
