import { describe, expect, it } from "vitest";
import { detailedRomFixture } from "@/utils/rom.fixtures";
import { romLogoPath } from "./romLogo";

describe("romLogoPath", () => {
  it("prefers the ScreenScraper logo over GOG's", () => {
    const rom = detailedRomFixture({
      ss_metadata: { logo_path: "roms/1/1/logo/ss.png" },
      gog_metadata: { logo_path: "roms/1/1/logo/gog.png" },
    });
    expect(romLogoPath(rom)).toBe("roms/1/1/logo/ss.png");
  });

  it("falls back to the GOG logo", () => {
    const rom = detailedRomFixture({
      gog_metadata: { logo_path: "roms/1/1/logo/logo.png" },
    });
    expect(romLogoPath(rom)).toBe("roms/1/1/logo/logo.png");
  });

  it("is null without a logo", () => {
    expect(romLogoPath(detailedRomFixture({}))).toBeNull();
  });
});
