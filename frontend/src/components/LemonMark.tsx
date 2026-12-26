/** Lemon's logo: one squeeze of juice. Source files are in brand/logo/. */
export function LemonMark({size = 24}: {size?: number}) {
  return (
    <img
      src="/static/favicon.svg"
      width={size}
      height={size}
      alt=""
      aria-hidden="true"
    />
  );
}
