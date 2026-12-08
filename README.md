# Konverter

Lille selvhostet service til at konvertere billeder og video i browseren.

- **Automatisk registrering** af filtype (HEIC, HEIF, AVIF, PNG, JPG, WebP, TIFF, MOV, MP4, MKV, AVI …) – også hvis endelsen er forkert.
- **Billeder** → JPG eller PNG (kvalitet kan vælges for JPG).
- **Video** → MP4 H.264 eller MP4 H.265 (HEVC), kvalitet: Høj / Middel / Lille fil. Kun CPU (libx264/libx265).
- **Metadata**: bevar eller fjern EXIF/GPS/dato (farveprofilen bevares altid).
- **Zip** med selvvalgt navn. **Auto-oprydning** af færdige filer (standard 24 timer).

## Kør på NUC'en

```bash
docker compose up -d --build
```

Åbn `http://<nuc-ip>:8088`. Skift port i `docker-compose.yml` hvis den er optaget.

| Miljøvariabel | Standard | Betydning |
|---|---|---|
| `CLEANUP_HOURS` | `24` | Slet filer efter så mange timer (`0` = aldrig) |
| `MAX_VIDEO_JOBS` | `1` | Videoer der konverteres samtidig |
| `MAX_IMAGE_JOBS` | `2` | Billeder der konverteres samtidig |

Filer ligger i `./data` (upload og resultat) og rydes automatisk. Ingen login – tænkt til LAN. Sæt den ikke direkte på internettet.

## Noter

- iPhone-HDR-film (HLG/Dolby Vision) ser udvasket ud som H.264 – vælg H.265, som bevarer 10 bit.
- Billeder med flere frames (animeret GIF, serier) konverteres som første billede.
