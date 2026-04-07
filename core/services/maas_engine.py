from decimal import Decimal, ROUND_HALF_UP
import calendar


def quantize_money(value):
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def maas_hesapla(
    yil,
    ay,
    maas_tutari=None,
    gunluk_ucret=None,
    geldigi_gun=0,
    gelmedigi_gun=0,
    izin_gun=0,
    mesai_saat=0,
    saatlik_ucret=None,
    prim=Decimal("0.00"),
):
    """
    TEK GERÇEK MAAŞ HESAPLAMA MOTORU

    Parametreler:
    - yil, ay
    - maas_tutari (aylık maaş varsa)
    - gunluk_ucret (yevmiye sistemi varsa)
    - geldigi_gun
    - gelmedigi_gun
    - izin_gun (Haftalık İzinler Buraya Sayılır)
    - mesai_saat
    - saatlik_ucret
    - prim
    """

    prim = Decimal(prim)

    # 🔹 Ay gün sayısı
    gun_sayisi = Decimal(calendar.monthrange(yil, ay)[1])

    # 🔹 Günlük ücret belirleme
    if maas_tutari:
        maas_tutari = Decimal(maas_tutari)
        gunluk = maas_tutari / gun_sayisi
    elif gunluk_ucret:
        gunluk = Decimal(gunluk_ucret)
        maas_tutari = gunluk * gun_sayisi
    else:
        raise ValueError("Maaş veya günlük ücret girilmeli")

    # 🔹 Ana hakediş (Haftalık izinler dahil hesaplama)
    # Personel 6 gün çalışıp 1 gün haftalık izin kullanıyorsa, 
    # izin günü de hakedişine eklenir ki maaşı eksilmesin.
    toplam_hakedis_gunu = Decimal(geldigi_gun) + Decimal(izin_gun)
    ana_hakedis = toplam_hakedis_gunu * gunluk

    # 🔹 Devamsızlık kesinti
    # Sadece personelin gelmediği (devamsızlık yaptığı) günler kesilir.
    kesinti = Decimal(gelmedigi_gun) * gunluk

    # 🔹 Mesai
    mesai_ucreti = Decimal("0.00")
    if mesai_saat and saatlik_ucret:
        mesai_ucreti = Decimal(mesai_saat) * Decimal(saatlik_ucret)

    # 🔹 Net maaş
    net = ana_hakedis - kesinti + mesai_ucreti + prim

    # 🔹 Yuvarlama
    return {
        "gunluk_ucret": quantize_money(gunluk),
        "ana_hakedis": quantize_money(ana_hakedis),
        "kesinti": quantize_money(kesinti),
        "mesai_ucreti": quantize_money(mesai_ucreti),
        "prim": quantize_money(prim),
        "net_maas": quantize_money(net),
    }