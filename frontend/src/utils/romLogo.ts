import type { DetailedRom } from "@/stores/roms";

/** The rom's stored logo, preferring ScreenScraper's over GOG's. */
export function romLogoPath(
  rom: Pick<DetailedRom, "ss_metadata" | "gog_metadata">,
): string | null {
  return rom.ss_metadata?.logo_path ?? rom.gog_metadata?.logo_path ?? null;
}
