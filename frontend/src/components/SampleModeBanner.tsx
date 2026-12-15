import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';

interface SampleModeBannerProps {
  isVisible: boolean;
  isResetting: boolean;
  onResetToRealBusiness: () => void;
}

export function SampleModeBanner({
  isVisible,
  isResetting,
  onResetToRealBusiness,
}: SampleModeBannerProps) {
  if (!isVisible) {
    return null;
  }
  return (
    <Banner
      status="info"
      container="section"
      collapsible={false}
      title="Exploring with a sample clothing brand"
      description="All numbers shown are safe sample data so you can see how Lemon works."
      endContent={
        <Button
          label="Switch to my real business"
          variant="secondary"
          size="sm"
          isLoading={isResetting}
          onClick={onResetToRealBusiness}
        />
      }
    />
  );
}
