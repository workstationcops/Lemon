import {useState} from 'react';
import {Card} from '@astryxdesign/core/Card';
import {Switch} from '@astryxdesign/core/Switch';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Heading, Text} from '@astryxdesign/core/Text';
import {CADetailsDisclosure} from '../../components/CADetailsDisclosure';
import {isCorporateEntity} from '../../lib/constants';
import type {BrandProfile} from '../../lib/types';

interface MarketplacesConnectSectionProps {
  profile: BrandProfile;
}

export function MarketplacesConnectSection({profile}: MarketplacesConnectSectionProps) {
  const [sellMarketplaces, setSellMarketplaces] = useState(false);
  const [gspSandbox, setGspSandbox] = useState(true);
  const isCorp = isCorporateEntity(profile.entity_type);

  return (
    <Card padding={4} variant="muted">
      <VStack gap={3}>
        <VStack gap={0.5}>
          <Heading level={4}>Marketplaces &amp; GST Portal</Heading>
          <Text type="supporting" color="secondary">
            Turn on extra marketplace tools only if you sell on Amazon, Flipkart, Blinkit, or Zepto.
          </Text>
        </VStack>

        <Switch
          label="I also sell on Amazon, Flipkart, Blinkit, or Zepto"
          description="Turns on 0.5% marketplace tax checks and quick-commerce PO matching."
          value={sellMarketplaces}
          onChange={setSellMarketplaces}
        />

        <Switch
          label="Stage GST returns in safe preview mode first"
          description="Checks every figure against GST rules before submitting anything live."
          value={gspSandbox}
          onChange={setGspSandbox}
        />

        <HStack>
          <CADetailsDisclosure
            details={`Filing auth rule: ${isCorp ? 'Class 3 Director DSC mandatory for companies/LLPs (CGST Rule 26(1)).' : 'EVC Phone OTP allowed for solo proprietorships & partnerships.'}`}
          />
        </HStack>
      </VStack>
    </Card>
  );
}
