"""Fill the certificate text of the six diploma courses in B2C, copied from
the website admin's certificate templates. A course that has text already, or
is named differently, is left alone."""
from django.db import migrations

TEXTS = {
    'Python Django Course In Nepal': (
        'With **150 hours** of training over **2.5 months**, the recipient is equipped to build '
        'scalable backend applications using Python and Django.'
    ),
    'Digital Marketing Course In Nepal': (
        'With **120 hours** of training over **2 months**, the recipient is equipped with essential '
        'digital marketing skills to plan, execute, and optimize effective online campaigns.'
    ),
    'Frontend Software Engineering Course in Nepal': (
        'With **150 hours** of training over **2.5 months**, the recipient is equipped to design and '
        'build engaging web experiences.'
    ),
    'UI/UX Training Course in Nepal': (
        'With **120 hours** of training over **2 months**, the recipient is equipped to design '
        'intuitive and engaging user experiences.'
    ),
    'Full-Stack MERN Course in Nepal': (
        'With **180 hours** of training over **3.5 months**, the recipient is equipped to build '
        'fullstack web applications using MongoDB, Express, React, and Node.js.'
    ),
    'Data science and machine learning': (
        'With **180 hours** of training over **3 months**, the recipient is equipped to analyze data '
        'and build machine learning models using Python.'
    ),
}


def fill(apps, schema_editor):
    Course = apps.get_model('course', 'Course')
    for name, text in TEXTS.items():
        Course._base_manager.filter(workspace__slug='b2c', name=name, certificate_text='').update(certificate_text=text)


class Migration(migrations.Migration):

    dependencies = [
        ('course', '0019_course_certificate_text'),
    ]

    operations = [
        migrations.RunPython(fill, migrations.RunPython.noop),
    ]
