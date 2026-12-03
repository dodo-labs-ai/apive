import type { Meta, StoryObj } from "@storybook/react-vite";
import { useState } from "react";
import { SectionNav, type NavSection } from "./SectionNav";

const SECTIONS: NavSection[] = [
  { key: "connection", label: "Confluence site" },
  { key: "scope", label: "Pages to sync", errorCount: 1 },
  { key: "details", label: "Details" },
];

const meta = {
  component: SectionNav,
  args: { sections: SECTIONS, current: "connection", onSelect: () => {}, "aria-label": "Settings sections" },
} satisfies Meta<typeof SectionNav>;
export default meta;
type Story = StoryObj<typeof meta>;

function Controlled() {
  const [current, setCurrent] = useState("connection");
  return (
    <div className="w-64">
      <SectionNav aria-label="Settings sections" sections={SECTIONS} current={current} onSelect={setCurrent} />
    </div>
  );
}

export const Sections: Story = { render: () => <Controlled /> };
