import { useId } from "react";

interface BrandMarkProps {
  className?: string;
}

const LEFT_CELL = "37,27 55.19,37.5 55.19,58.5 37,69 18.81,58.5 18.81,37.5";
const RIGHT_CELL = "59,27 77.19,37.5 77.19,58.5 59,69 40.81,58.5 40.81,37.5";

/** The Apive mark: two linked hexagon cells on a navy tile, their overlap in orange. */
export function BrandMark({ className }: BrandMarkProps) {
  const overlapId = useId();
  return (
    <svg viewBox="0 0 96 96" role="img" aria-label="Apive" className={className}>
      <rect x="4" y="4" width="88" height="88" rx="22" fill="#111827" stroke="#334155" strokeWidth="2" />
      <defs>
        <clipPath id={overlapId}>
          <polygon points={RIGHT_CELL} />
        </clipPath>
      </defs>
      <polygon points={LEFT_CELL} className="fill-brand" clipPath={`url(#${overlapId})`} />
      <polygon points={RIGHT_CELL} fill="none" stroke="#FFFFFF" strokeWidth="6.5" strokeLinejoin="round" />
      <polygon points={LEFT_CELL} fill="none" stroke="#FFFFFF" strokeWidth="6.5" strokeLinejoin="round" />
    </svg>
  );
}
