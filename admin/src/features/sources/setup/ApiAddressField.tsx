import { useId } from "react";
import { Input } from "@/ui/input";
import { Label } from "@/ui/label";

/** The API can listen on a different port from the admin page. */
export const LOCAL_API_ORIGIN = "http://127.0.0.1:8765";

export function ApiAddressField({
  value, onChange, onConfirm, invalid, oss,
}: {
  value: string;
  onChange: (value: string) => void;
  onConfirm: () => void;
  invalid: boolean;
  oss: boolean;
}) {
  const id = useId();
  return (
    <div className="space-y-1.5">
      <Label htmlFor={id}>Apive API address</Label>
      <Input
        id={id}
        value={value}
        placeholder="https://apive.example.com"
        autoComplete="off"
        aria-invalid={invalid || undefined}
        aria-describedby={id + "-hint"}
        onChange={(event) => onChange(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === "Enter") {
            event.preventDefault();
            onConfirm();
          }
        }}
      />
      <p id={id + "-hint"} role={invalid ? "alert" : undefined} className={invalid ? "text-xs text-tone-danger-foreground" : "text-xs text-muted-foreground"}>
        {invalid
          ? "Enter the HTTPS server address or an HTTP loopback address, without a path or credentials."
          : oss
            ? "Use the loopback address where Apive is listening. The default is http://127.0.0.1:8765."
            : "Use the address of your trusted Apive server."}
      </p>
    </div>
  );
}
