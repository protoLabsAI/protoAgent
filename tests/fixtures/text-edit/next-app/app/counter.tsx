"use client";

import { useState } from "react";

export default function Counter() {
  const [count, setCount] = useState(0);
  return (
    <section className="flex flex-col gap-2">
      <h2 className="text-xl font-semibold">Try the counter</h2>
      <p className="hint">{"Tap the button to count."}</p>
      <button type="button" onClick={() => setCount(count + 1)}>
        Clicked {count} times
      </button>
    </section>
  );
}
