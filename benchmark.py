import timeit

from date_parser import DateParser


def run_benchmark():
    parser = DateParser()
    test_cases = [
        "сегодня",
        "вчера",
        "эта неделя",
        "прошлая неделя",
        "этот месяц",
        "прошлый месяц",
        "этот квартал",
        "прошлый квартал",
        "2 квартал 2024",
        "первый квартал",
        "май",
        "июнь 2024",
        "с мая по июнь",
        "с 15 мая по 20 июня",
        "последние 7 дней",
        "последние 2 недели",
        "2024-01-01",
        "с 2024-01-01 по 2024-01-31",
        "какой-то непонятный текст",
        "в следующем году",
    ]

    def test():
        for case in test_cases:
            parser.parse_period(case)

    # warm up
    test()

    number = 10000
    total_time = timeit.timeit(test, number=number)
    print(f"Total time for {number} iterations: {total_time:.4f} seconds")


if __name__ == "__main__":
    run_benchmark()
