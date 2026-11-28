---
name: bodychief
description: Planowanie menu i zamawianie diety Body Chief przez Home Assistant językiem naturalnym. Używaj, gdy użytkownik mówi o Body Chief, wyborze posiłków ("wybieramy 3 dni", "co jest na obiad w czwartek"), dodatkach z innych diet, promocjach albo zamówieniu diety ("dodaj mi dietę na 20 dni, wt-pt").
---

# Body Chief przez Home Assistant

Wszystko idzie przez usługi integracji `bodychief`, wywoływane narzędziem
`mcp__ha__ha_call_service` z `domain="bodychief"` i `return_response=true`.
Odpowiadaj po polsku, w formie neutralnej płciowo (bez "wybrałem/wybrałam":
"wybrano", "proponuję", "zapisane").

## Zasady bezpieczeństwa

- **Nigdy nie płać i nie finalizuj zamówienia.** `prepare_order` z
  `confirm: true` tworzy tylko koszyk; adres, zgody i płatność robi użytkownik.
- Zmiany menu (`select_dishes`, `auto_select`) wykonuj dopiero po wyraźnym
  "OK / tak / bierz" od użytkownika. Wcześniej możesz użyć `dry_run: true`.
- Dodatki z innych diet kosztują: najpierw `add_addon_meal` bez `confirm`
  (wycena), pokaż cenę, `confirm: true` dopiero po zgodzie. Po potwierdzeniu
  zmiana czeka na płatność na stronie (`payment_url` w odpowiedzi).

## "Wybieramy 3 dni"

1. `get_menu_options` z `{"days": 3}` (albo `dates`, `start_date`, `meals`).
   Domyślnie zaczyna od najbliższego dnia bez wyboru i zwraca też dodatki.
2. Dla każdego dnia (`days[]`) i posiłku (`meals[]`) pokaż:
   - **Tabela 1, Twoja dieta**: `options[]` z kolumnami: danie, kcal, B, T, W,
     alergeny. Oznacz ⭐ `suggested_dish_id`, a 🔒 obecny wybór
     (`current.customer_selected`). Pomijaj `blocked` albo oznacz je ⛔ z powodem.
   - **Tabela 2, z innych diet** (`addons[]`): dieta, danie, cena, kcal, B, T, W.
     Pomiń, jeśli pusta albo `addons_orderable` jest false (stary system).
3. Zaproponuj zestaw na dzień z `suggestion` (tylko posiłki bez wyboru)
   i podaj sumę z `suggestion_totals` (kcal · B · T · W). Krótko uzasadnij
   na podstawie `reasons` (np. "lubisz", "dawno nie było", "więcej białka").
   Pokaż termin wyboru (`deadline`).
4. Na "OK" wywołaj `select_dishes` z
   `{"selections": [{"date": "...", "meal": <slot>, "dish_id": "..."}, ...]}`
   dla wszystkich zaakceptowanych pozycji (wiele dni w jednym wywołaniu).
   Zmiany użytkownika ("w środę zamiast curry weź łososia") nanieś przed
   wywołaniem. Potwierdź listą z `applied`. Jeśli odpowiedź ma `changes`
   z `payment_url`, przekaż ten link.

Posiłki (`meal`): 1 I śniadanie, 2 II śniadanie, 3 obiad, 4 podwieczorek,
5 kolacja. Usługi przyjmują też nazwy.

Inne:
- "wybierz sam" → `auto_select` (opcjonalnie `dates`, `dry_run`).
- "nie lubię X" → `rate_dish` `{"title": "...", "rating": 1}`.
- Stałe wykluczenia (alergeny, słowa) są w opcjach integracji w HA.
- Automatyczny wybór działa sam: N minut przed terminem (domyślnie 10)
  uzupełnia puste posiłki i wysyła powiadomienie. Następny przebieg pokazuje
  sensor "Automatyczny wybór menu".

## Promocje i makro

- `get_promotions`: aktywne i zapowiedziane, z kodami i datami końca.
- Makro dnia: sensory `sensor.*_today_calories`, `_today_protein`, `_today_fat`, `_today_carbohydrates` (jutro jest
  w atrybutach). Kalendarz `calendar.*_menu` ma dania i sumy w opisie.

## "Dodaj mi dietę na 20 dni, wt-pt"

1. `prepare_order` z `{"days": 20, "weekdays": "wt-pt"}`. Dieta, kcal
   i posiłki domyślnie są jak w obecnym zamówieniu, a start to dzień po jego
   końcu. Na życzenie podaj `diet`, `kcal`, `meals`, `start_date`.
2. Pokaż: dietę, kcal, posiłki, pierwszy i ostatni dzień, liczbę dni, cenę
   za dzień (i promocyjną), `estimated_total` oraz aktywną promocję
   (`get_promotions`), jeśli jest kod.
3. Na "OK" wywołaj ponownie z `confirm: true`. Powstaje koszyk (`cart_id`).
4. Sklep trzyma numer koszyka tylko w przeglądarce. Zaproponuj otwarcie
   koszyka w Chrome. Po zgodzie, na otwartej i zalogowanej karcie
   bodychief.pl, wykonaj `browser_snippet` (ustawia `cart-storage`
   i przechodzi do /koszyk). Alternatywa: użytkownik wkleja go sam
   w konsoli. Dalej (adres, zgody, płatność) robi użytkownik.
5. Menu nowych dni wybiera się potem tak samo: "wybieramy..." albo auto-wybór.

Błędy (`OrderError`, "nie da się już zmienić") są po polsku i można je
przekazać użytkownikowi wprost.
