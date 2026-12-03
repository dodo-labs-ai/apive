import type { Meta, StoryObj } from "@storybook/react-vite";
import { ReadOnlyValue } from "./ReadOnlyValue";

const meta = {
  component: ReadOnlyValue,
  args: { id: "wiki-url", label: "Wiki URL", value: "https://wiki.example.com", hint: "Set when the source was created." },
} satisfies Meta<typeof ReadOnlyValue>;
export default meta;
type Story = StoryObj<typeof meta>;

export const Value: Story = {};

export const NotCopyable: Story = {
  args: { id: "source-access", label: "Who can use this source?", value: "Only me", hint: "Change it with “Change who can use this source” in the source's menu.", copyable: false },
};
