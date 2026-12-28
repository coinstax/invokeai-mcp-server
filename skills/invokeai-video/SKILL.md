---
name: invokeai-video
description: Výroba videa z obrázku (Wan 2.2 I2V) v InvokeAI přes MCP server invokeai - scénář záběrů, parametry, spuštění renderu a předání odkazu ke stažení. Použij, když uživatel chce video, animaci obrázku, scénář záběrů nebo se ptá na stav či nastavení renderu.
---

# Video v InvokeAI

InvokeAI umí jen **video z obrázku** (Wan 2.2 I2V A14B), ne z pouhého textu.
Render spouští nástroj `generate_video`. Video má nejvýš 81 snímků (asi 5 s).

## Nástroje

| Nástroj | K čemu |
| --- | --- |
| `get_queue_status` | zda InvokeAI zrovna počítá |
| `list_models` | zda je k dispozici model na obrázky (`main`, jiný než `wan`) |
| `generate_image`, `img2img` | výroba nebo úprava prvního snímku |
| `generate_video` | zadání renderu; hned vrátí `batch_id` |
| `get_generation_result` | čekání na výsledek, náhled, odkaz |

## Postup

1. Zeptej se najednou jen na to, co chybí: první snímek, co se má hýbat (scéna,
   kamera), délka, na šířku nebo na výšku, zkouška nebo výsledná verze.
2. Sestav scénář po záběrech. Jeden záběr = jeden obrázek + jeden pohyb.
   Delší příběh rozděl na záběry.
3. Ukaž prompt a parametry. Render zabere GPU na mnoho minut, proto ho spusť
   až po potvrzení, pokud uživatel rovnou neřekl, ať to spustíš.
4. Zavolej `get_queue_status`. Když se počítá, řekni, že úloha bude čekat.
5. Zavolej `generate_video` s vlastním `idempotency_key` (např.
   `kocka-zaber1-v1`) a zapamatuj si `batch_id`.
6. Volej `get_generation_result`, dokud video není hotové. Jedno volání čeká
   nejvýš 25 s. Uživateli občas napiš, že render běží.
7. Zkontroluj náhled (snímky od začátku do konce) a předej odkaz ke stažení.

## První snímek

`image_path` přijímá jedno ze dvou:

- **`image_name`** z předchozího `generate_image` / `img2img`, nebo obrázku
  nahraného ve webovém rozhraní InvokeAI,
- **cestu k souboru na serveru, kde běží MCP server.** U serveru za mcprack
  to není počítač uživatele; soubor z jeho disku nebo příloha z chatu takhle
  předat nejde. Požádej ho, ať obrázek nahraje do InvokeAI a pošle `image_name`.

Obrázek vyrob v poměru stran videa: k 832×480 např. 1344×768, na výšku 768×1344
(model SDXL).

## Parametry

| Parametr | Výchozí | Poznámka |
| --- | --- | --- |
| `width` × `height` | 832×480 | násobky 16, 256–1280; na výšku 480×832 |
| `num_frames` | 33 (2 s) | tvar 4n+1: 49 = 3 s, 81 = 5 s |
| `fps` | 16 | 8–30 |
| `steps` | 4 | instalovaná LoRA je na 4 kroky, neměň |
| `seed` | náhodný | při ladění promptu zadej pevný |

Modely, VAE a LoRA vybírá server sám.

Doba renderu: 832×480, 33 snímků zhruba 12 minut; delší nebo větší video
trvá nejméně úměrně déle. Grafickou paměť sdílí s LLM serverem, ten se během
renderu může zpomalit. U delších záběrů doporuč nejdřív 2s zkoušku se stejným
seedem.

## Opakování a chyby

- **Nikdy nezadávej render znovu jen proto, že ještě neskončil.** Volej
  `get_generation_result` se stejným `batch_id`.
- Když volání `generate_video` selže nebo vyprší, zopakuj ho se **stejným**
  `idempotency_key` a stejnými parametry; nic se nezařadí dvakrát.
- Nová verze záběru potřebuje **nový** klíč, jinak se vrátí ta stará.
- Když server klíče nepodporuje, ověř frontu přes `get_queue_status`, než
  zavoláš znovu bez klíče.
- Výsledek vyzvedni brzy po dokončení: prohledává se jen 50 nejnovějších
  položek fronty.

## Předání výsledku

- **`Download link`** (`…/invokeai-files/…/*.mp4`): dej ho uživateli celý
  i s dobou platnosti. Funguje bez přihlášení, takže ho může otevřít kdokoli,
  kdo ho dostane; upozorni na to.
- **`Video URL`** míří do vnitřní sítě a chce přihlášení do InvokeAI. Nevydávej
  ho za odkaz ke stažení.
- Když odkaz ke stažení ve výsledku není (provozovatel ho nepovolil), video je
  v galerii InvokeAI pod `Video Name`.
- `include_media`: nech `preview`. `inline` vloží celé MP4 a stojí mnoho tokenů.

## Prompt

Piš anglicky. Popisuj **pohyb**, ne to, co už je na obrázku vidět:
`<co se hýbe a jak>, <co dělá kamera>, <nálada / tempo>`

Příklad: `clouds drift slowly across the sky, the tree sways gently in the wind,
calm cinematic motion`

Na 2 s patří jeden pohyb. Více dějů v jednom záběru model míchá dohromady.

| Scénář | Pohyb | Kamera | Délka |
| --- | --- | --- | --- |
| Oživená krajina | mraky, voda, listí | `static camera` | 2–3 s |
| Produkt | pomalé otočení, odlesky | `slow orbit around the object` | 3 s |
| Portrét | mrknutí, lehký úsměv, vlasy ve větru | `slow push in` | 2 s |
| Úvod videa | mlha, světlo | `slow dolly forward` | 5 s |
